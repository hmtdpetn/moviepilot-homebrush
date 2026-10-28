"""MoviePilot V3 family brushing: four existing stations plus API-only Dolby."""
from copy import deepcopy
from threading import Event
from pathlib import Path

from app.sdk.plugin import _PluginBase
from app.sdk.network import SitesHelper
from app.sdk.services import DownloaderHelper
from app.sdk.logging import logger
from app.db.oper.site import SiteOper

from .policy import SPECS, GuardError, defaults, parse_config
from .engine import Engine, Journal, FeedControl, RUN_LOCK, FEED_LOCK
from .transport import Access, Source, MpSender
from .qb import QbPort
from .traffic import Traffic, page as traffic_page


class HomeBrush(_PluginBase):
    """One new plugin, not a second Vertex instance or a renamed stock BrushFlow."""
    plugin_name = '家庭刷流'
    plugin_desc = '五站共享空间；免费截止提前暂停；精确任务与独占文件回收。'
    plugin_icon = 'mdi-home-sync-outline'
    plugin_version = '0.1.7'
    plugin_author = 'local family integration'
    author_url = 'https://github.com/jxxghp/MoviePilot-Plugins'
    plugin_config_prefix = 'homebrush_'
    plugin_order = 22
    auth_level = 2

    def init_plugin(self, config=None):
        """Validate a draft without any network, downloader creation or auto-run."""
        self.stop_service()
        self._cancel = Event()
        self._error = ''
        self._config_error = ''
        self._last_error = ''
        self._traffic_error = ''
        self._feed_error = ''
        self._feed_control = None
        self._feed_generations = {}
        self._traffic = Traffic(self.get_data_path() / 'traffic.sqlite3')
        self._engine = None
        try:
            self._journal = Journal(self.get_data_path() / 'family.json')
            try:
                self._config, self._tasks = parse_config(config)
                pending = [r for r in self._journal.data['records'].values() if r['phase'] != 'removed']
                if any(r['downloader'] != self._config['downloader'] for r in pending):
                    raise GuardError('现有预留尚未处理，不能更换下载器')
            except GuardError as error:
                old = self._journal.data.get('last_config')
                if not old:
                    raise
                self._config_error = str(error)
                self._config, self._tasks = parse_config({**old, 'enabled': False})
        except GuardError as error:
            self._config = defaults()
            self._tasks = []
            self._error = str(error)
        if not self._error:
            # Record each actual off/on transition at configuration time, even
            # if all schedules are disabled or an old request has not returned.
            self._feed_control = FeedControl(self._journal)
            try:
                if self._config_error and self._feed_control.path.exists():
                    saved = self._feed_control.read()
                    self._feed_generations = {key:value['generation'] for key,value in saved['sites'].items()}
                else:
                    config, tasks = ((self._config, self._tasks) if not self._config_error
                                     else parse_config(self._journal.data['last_config']))
                    self._feed_generations = self._feed_control.configure(config, tasks, self._journal.data)
            except Exception as error:
                # A feed-control failure blocks discovery, not local deadline
                # protection for already-owned tasks.
                self._feed_error = str(error) if isinstance(error, GuardError) else type(error).__name__

    def get_state(self):
        """Keep MP's service projection alive while old reservations need guarding."""
        if getattr(self, '_error', ''):
            return False
        journal = getattr(self, '_journal', None)
        has_records = bool(journal and any(r['phase'] != 'removed' for r in journal.data['records'].values()))
        return bool(getattr(self, '_config', {}).get('enabled') or has_records)

    @staticmethod
    def get_command():
        """No chat command or external automation can start site access."""
        return []

    def get_api(self):
        """No unauthenticated custom mutation endpoints are added."""
        return []

    def get_service(self):
        """Local deadline protection persists even if new admissions are disabled."""
        if not getattr(self, '_journal', None) or self._error:
            return []
        has_records = any(r['phase'] != 'removed' for r in self._journal.data['records'].values())
        if not (self.get_state() or has_records):
            return []
        return [dict(id='HomeBrushTick', name='家庭刷流截止与准入', trigger='interval',
                     func=self.tick, kwargs={'seconds': 30}),
                dict(id='HomeBrushTraffic', name='家庭刷流速度采样', trigger='interval',
                     func=self.sample_traffic, kwargs={'seconds': 30})]

    def sample_traffic(self):
        """Separate read-only sampler: a PT queue wait cannot freeze transfer statistics."""
        cancel = self._cancel
        engine = self._engine
        if cancel.is_set() or self._error or engine is None:
            return
        try:
            journal = Journal(self._journal.path)
            rows = {r['hash']: r for r in engine.qb.statistics_snapshot()}
            selected = [(record, rows[record['hash']])
                        for record in journal.data['records'].values()
                        if record['phase'] in {'bound', 'deleting'}
                        and record['downloader'] == self._config['downloader']
                        and engine.matches(record, rows.get(record['hash']))]
            if cancel.is_set():
                return
            self._traffic.record(journal.data['owner'], selected)
            self._traffic_error = ''
        except Exception as error:
            # Stats failure is isolated from the task lifecycle and never logs
            # raw client/SQLite errors or credential-bearing exception messages.
            self._traffic_error = type(error).__name__

    def _lookup(self, site_id):
        """Read the saved numeric site ID, including disabled configuration drafts."""
        site = SiteOper().get(site_id)
        if site is None:
            return None
        # Keep native API routing metadata, but bind credentials and the requested
        # website URL to the exact saved record, never an indexer alias/string ID.
        result = dict(SitesHelper().get_indexer(site.domain) or {})
        for key in ('id', 'name', 'url', 'cookie', 'rss', 'ua', 'apikey', 'token',
                    'proxy', 'render', 'timeout', 'is_active',
                    'limit_interval', 'limit_count', 'limit_seconds'):
            result[key] = getattr(site, key, None)
        result['domain'] = site.url
        return result

    def tick(self):
        """Lazily bind only an already connected qB service during scheduled work."""
        cancel = self._cancel
        if cancel.is_set() or self._error:
            return
        config, tasks, journal = self._config, self._tasks, self._journal
        control, generations = self._feed_control, self._feed_generations
        try:
            engine = self._engine
            if engine is None:
                service = DownloaderHelper().get_service(name=config['downloader'])
                if not service or service.type != 'qbittorrent':
                    raise GuardError('请选择MP中已配置的同一个qB下载器')
                instance = service.instance
                # Access only an existing connection; never call reconnect or
                # instantiate Qbittorrent, which can change global preferences.
                client = getattr(instance, 'qbc', None)
                if client is None:
                    raise GuardError('现有qB连接不可用，不自动重连或修改偏好')
                active = lambda: not cancel.is_set()
                access = Access(journal, MpSender(), active=active)
                source = Source(config, access, self._lookup)
                engine = Engine(config, tasks, journal, source, QbPort(client), active=active,
                                feed_control=control, feed_generations=generations)
                with FEED_LOCK:
                    if cancel.is_set() or self._cancel is not cancel:
                        return
                    self._engine = engine
            engine.tick()
        except Exception as error:
            if cancel.is_set():
                return
            # Never log the raw message of SDK/HTTP errors (can contain secrets).
            self._last_error = str(error) if isinstance(error, GuardError) else type(error).__name__
            logger.warning('家庭刷流已保持保护状态：%s', self._last_error)

    def stop_service(self):
        """Cancel queued requests/admissions; do not stop containers or old seeds."""
        with FEED_LOCK:
            if getattr(self, '_cancel', None):
                self._cancel.set()

    def get_form(self):
        """Use MP native Vuetify forms: numeric fields are actual editable inputs."""
        try:
            downloaders = [dict(title=name, value=name) for name in (DownloaderHelper().get_configs() or {})]
        except Exception:
            downloaders = []
        try:
            sites = [dict(title=x.name, value=x.id) for x in SiteOper().list() or []]
        except Exception:
            sites = []
        def field(model, label, component='VTextField', **props):
            # External labels avoid two adjacent outlined fields competing for
            # the same floating-label line in MP's native form container.
            columns = dict(cols=12, md=6, **{'class': 'pt-2 pb-4'})
            if component in {'VSwitch', 'VCheckbox'}:
                columns['md'] = 12
                return dict(component='VCol', props=columns, content=[dict(
                    component=component, props=dict(model=model, label=label,
                        density='comfortable', **{'hide-details': 'auto'}, **props))])
            if model in {'downloader', 'root'} or model.endswith('_site_id'):
                columns['md'] = 12
            control_id = 'homebrush-' + model
            return dict(component='VCol', props=columns, content=[
                dict(component='VLabel', props={'for': control_id,
                    'class': 'd-block mb-2 text-wrap text-body-2',
                    'style': 'white-space: normal; line-height: 1.5;'}, text=label),
                dict(component=component, props=dict(model=model, id=control_id,
                    variant='outlined', density='comfortable',
                    **{'aria-label': label, 'hide-details': 'auto'}, **props))])
        components = [dict(component='VAlert', props=dict(type='info', variant='tonal'),
            text='仅管理本插件新登记任务。五站共用十进制GB预算；不自动迁移旧Vertex/IYUU任务。杜比仅走MP API，禁止Cookie/UA/浏览器回退。')]
        general_fields = [
            field('enabled', '启用新增家庭刷流', 'VSwitch'),
            field('downloader', '现有qB下载器', 'VSelect', items=downloaders),
            field('budget_gb', '家庭共享预算（GB）', type='number', min=1),
            field('legacy_reserved_gb', '旧任务保留占用（GB，核实清理后再下调）', type='number', min=0),
            field('reserve_gb', '物理安全余量（GB）', type='number', min=1),
            field('root', '独立刷流根目录'),
            field('upload_gate_kib', '当前上行达到此值不新增（KiB/s，0关闭）', type='number', min=0),
            field('stalled_minutes', '连续无下载速度清理（分钟，0关闭）', type='number', min=0, max=10080),
        ]
        components.append(dict(component='VRow', props={'class': 'mt-2'}, content=general_fields))
        components.append(dict(component='VAlert', props=dict(type='info', variant='tonal'), text=
            '无速清理仅针对本插件仍在下载的未完成任务：连续下载速度为0达到设定时长后，删除任务及核实独占的文件。恢复下载即重新计时；人工暂停、排队、校验和已完成做种不计时。'))
        components.append(dict(component='VAlert', props=dict(type='info', variant='tonal'),
            text='以下是实际启用条件，不是说明开关。只有对应事项完成后才确认；勾选本身不会迁移旧任务或修改IYUU。'))
        components.append(dict(component='VRow', content=[
            field('cutover_confirmed', '已完成旧刷流任务及容量衔接', 'VCheckbox'),
            field('iyuu_exclusion_confirmed', '已确认IYUU排除本刷流目录', 'VCheckbox'),
        ]))
        panels = []
        for key, (title, _, _, _, _) in SPECS.items():
            items = [field(key + '_enabled', '启用本站新增', 'VSwitch'),
                     field(key + '_site_id', 'MP中对应的站点', 'VSelect', items=sites)]
            for name, label in [('poll_minutes', 'RSS/API读取周期（分钟）'), ('interval', '详情及取种最小间隔（秒）'),
                                ('max_downloads', '本站同时活跃下载上限'), ('min_gb', '最小体积（GB）'),
                                ('max_gb', '最大体积（GB）'), ('before_minutes', '免费截止提前暂停（分钟）')]:
                items.append(field(key + '_' + name, label, type='number'))
            if key == 'hddolby':
                items.insert(0, dict(component='VAlert', props=dict(type='warning'), text=
                    'API固定使用已核验的www.uhddolby.com入口。MP站点Cookie/UA/请求头留空、浏览器仿真关闭；不启用本站其他自动任务。插件所有API/取种共用40次/滚动小时。'))
                items += [
                    field('dolby_contract_confirmed', '杜比API字段与域名已核验', 'VCheckbox'),
                    field('dolby_other_jobs_disabled', '杜比其他自动任务已关闭', 'VCheckbox'),
                ]
            panels.append(dict(component='VExpansionPanel', content=[
                dict(component='VExpansionPanelTitle', text=title),
                dict(component='VExpansionPanelText', content=[
                    dict(component='VRow', props={'class': 'mt-2'}, content=items)])]))
        components.append(dict(component='VExpansionPanels', props=dict(multiple=True), content=panels))
        return [dict(component='VForm', content=components)], defaults()

    def get_page(self):
        """Display safe summaries and persistent pause/recycle events."""
        if getattr(self, '_error', ''):
            return [dict(component='VAlert', props=dict(type='error'), text=self._error)]
        data = self._journal.data if getattr(self, '_journal', None) else {'records': {}, 'events': []}
        records = [r for r in data['records'].values() if r['phase'] != 'removed']
        legacy = self._config.get('legacy_reserved_gb', 0)
        used = legacy + sum(r['size'] for r in records) / 1_000_000_000
        out = [dict(component='VAlert', props=dict(type='info'), text=
                    f"共享占用 {used:.3f} / {self._config['budget_gb']} GB（含旧任务保留 {legacy:.3f} GB）；未完成暂停种保留，已完成只在需要空间时安全回收。")]
        minutes = self._config.get('stalled_minutes', 20)
        out.append(dict(component='VAlert', props=dict(type='info', variant='tonal'), text=
            f'连续无下载速度清理：{minutes}分钟；仅未完成且仍在下载的任务，删除任务及独占文件。' if minutes else '连续无下载速度清理：已关闭。'))
        held = sum(bool(r.get('stall_cleanup_hold')) for r in records)
        if held:
            out.append(dict(component='VAlert', props=dict(type='warning'), text=
                f'{held}个任务的无速清理未能安全确认，已保留任务/预算，不自动重放删除；请查看下方事件。'))
        if getattr(self, '_last_error', ''):
            out.append(dict(component='VAlert', props=dict(type='warning'), text=self._last_error))
        if getattr(self, '_config_error', ''):
            out.append(dict(component='VAlert', props=dict(type='warning'), text=self._config_error + '；仍使用原下载器执行截止保护。'))
        if getattr(self, '_feed_error', ''):
            out.append(dict(component='VAlert', props=dict(type='warning'), text=self._feed_error + '；本地截止保护继续运行。'))
        try:
            out.extend(traffic_page(self._traffic.read()))
        except Exception as error:
            out.append(dict(component='VAlert', props=dict(type='warning'), text='速度统计暂不可读：' + type(error).__name__))
        if getattr(self, '_traffic_error', ''):
            out.append(dict(component='VAlert', props=dict(type='warning'), text='速度采样暂未更新：' + self._traffic_error + '；不影响原刷流截止保护。'))
        for event in reversed(data['events'][-40:]):
            kind = {'stalled_deleted':'无速超时：任务及文件已删除',
                    'stalled_cleanup_hold':'无速清理保留待核对'}.get(event['kind'], event['kind'])
            out.append(dict(component='VCard', props=dict(variant='outlined'), content=[
                dict(component='VCardText', text=f"{event['site']} · {kind} · {event.get('reason', event.get('error_type', ''))}")]))
        return out
