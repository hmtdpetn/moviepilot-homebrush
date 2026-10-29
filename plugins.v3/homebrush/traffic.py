"""Bounded local transfer telemetry for exact HomeBrush tasks; no network or qB writes.

Like Vertex's tracker accounting, speeds are summed and flow uses counter deltas.
Sites come from the private admission ledger, never from credential-bearing URLs.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import math
import sqlite3
import time

from .policy import SPECS

TZ = timezone(timedelta(hours=8))
SAMPLE_SECONDS = 30
RETENTION = 86400
MIB = 1024 ** 2


def count(value):
    """Unknown, negative and nonfinite counters must not become traffic."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value) if math.isfinite(value) and value >= 0 else None


def size(value, rate=False):
    if value is None:
        return '—'
    number = float(value)
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
        if number < 1024 or unit == 'TiB':
            return f'{number:.2f} {unit}' + ('/s' if rate else '')
        number /= 1024


class Traffic:
    """Independent SQLite telemetry; failures cannot block admission or deadline protection."""

    def __init__(self, path):
        self.path = Path(path)

    def _open(self, create=False):
        if self.path.is_symlink():
            raise ValueError('统计文件不能是符号链接')
        if create:
            db = sqlite3.connect(str(self.path), timeout=2)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks (
                    identity TEXT PRIMARY KEY, site TEXT NOT NULL, title TEXT NOT NULL,
                    first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,
                    last_dl INTEGER, last_ul INTEGER, known_dl INTEGER NOT NULL,
                    known_ul INTEGER NOT NULL, dl_speed INTEGER NOT NULL, ul_speed INTEGER NOT NULL,
                    progress REAL NOT NULL, state TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS totals (
                    site TEXT PRIMARY KEY, download INTEGER NOT NULL, upload INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS daily (
                    day TEXT NOT NULL, site TEXT NOT NULL, download INTEGER NOT NULL,
                    upload INTEGER NOT NULL, PRIMARY KEY(day, site));
                CREATE TABLE IF NOT EXISTS samples (
                    time INTEGER NOT NULL, site TEXT NOT NULL, download INTEGER NOT NULL,
                    upload INTEGER NOT NULL, tasks INTEGER NOT NULL, PRIMARY KEY(time, site));
            ''')
        else:
            db = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    def record(self, owner, rows, now=None):
        """Rows have already passed Engine.matches; never call this with tag-only ownership."""
        now = int(time.time() if now is None else now)
        bucket = now // SAMPLE_SECONDS * SAMPLE_SECONDS
        day = datetime.fromtimestamp(now, TZ).date().isoformat()
        db = self._open(create=True)
        try:
            with db:
                meta = dict(db.execute('SELECT key, value FROM meta').fetchall())
                if meta.get('owner', owner) != owner:
                    raise ValueError('统计归属不符，不清空旧统计')
                if bucket <= int(meta.get('last_sample', '-1')):
                    return False
                started = int(meta.get('started', now))
                for key, value in (('owner', owner), ('started', str(started))):
                    db.execute('INSERT OR IGNORE INTO meta VALUES (?, ?)', (key, value))
                grouped = {key: [0, 0, 0] for key in SPECS}
                identities = set()
                for record, row in rows:
                    site = record['site']
                    identity = f"{record['hash']}:{record['added_on']}:{site}"
                    if site not in grouped or identity in identities:
                        continue
                    identities.add(identity)
                    old = db.execute('SELECT * FROM tasks WHERE identity=?', (identity,)).fetchone()
                    counters = [count(row.get('downloaded')), count(row.get('uploaded'))]
                    known, deltas = [], []
                    for index, field in enumerate(('dl', 'ul')):
                        current = counters[index]
                        previous = old['last_' + field] if old else None
                        delta = (max(current - previous, 0) if current >= previous else current) if current is not None and previous is not None else 0
                        # First observation includes the existing lifetime counter in
                        # known totals, but never attributes old traffic to today.
                        initial = current or 0
                        increment = initial if previous is None and current is not None else delta
                        known.append(old['known_' + field] + increment if old else initial)
                        deltas.append(delta if old else (initial if record['added_on'] >= started else 0))
                        if current is None:
                            counters[index] = previous
                    speeds = [count(row.get('dlspeed')) or 0, count(row.get('upspeed')) or 0]
                    progress = row.get('progress', 0)
                    progress = float(progress) if isinstance(progress, (int, float)) and math.isfinite(progress) else 0
                    values = (identity, site, str(row.get('name', record.get('title', '')))[:500],
                              old['first_seen'] if old else now, now, *counters, *known, *speeds,
                              max(0, min(1, progress)), str(row.get('state', 'unknown'))[:40])
                    db.execute('INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', values)
                    # Preserve all known bytes even after task retention expires.
                    total_delta = [known[i] - old['known_' + f] if old else known[i]
                                   for i, f in enumerate(('dl', 'ul'))]
                    db.execute('INSERT INTO totals VALUES (?,?,?) ON CONFLICT(site) DO UPDATE SET download=download+excluded.download, upload=upload+excluded.upload',
                               (site, *total_delta))
                    db.execute('INSERT INTO daily VALUES (?,?,?,?) ON CONFLICT(day,site) DO UPDATE SET download=download+excluded.download, upload=upload+excluded.upload',
                               (day, site, *deltas))
                    grouped[site][0] += speeds[0]
                    grouped[site][1] += speeds[1]
                    grouped[site][2] += 1
                for site, values in grouped.items():
                    db.execute('INSERT INTO samples VALUES (?,?,?,?,?)', (bucket, site, *values))
                db.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('last_sample', str(bucket)))
                db.execute('DELETE FROM samples WHERE time<?', (now - RETENTION,))
                db.execute('DELETE FROM tasks WHERE last_seen<?', (now - 30 * RETENTION,))
                cutoff = (datetime.fromtimestamp(now, TZ).date() - timedelta(days=30)).isoformat()
                db.execute('DELETE FROM daily WHERE day<?', (cutoff,))
            return True
        finally:
            db.close()

    def read(self, now=None):
        """A read-only page snapshot never requests qB or samples/changes the ledger."""
        now = int(time.time() if now is None else now)
        if not self.path.exists():
            return None
        db = self._open()
        try:
            with db:
                db.execute('BEGIN')
                meta = dict(db.execute('SELECT key,value FROM meta').fetchall())
                last = int(meta.get('last_sample', '0'))
                day = datetime.fromtimestamp(now, TZ).date().isoformat()
                totals = {r['site']: dict(r) for r in db.execute('SELECT * FROM totals')}
                daily = {r['site']: dict(r) for r in db.execute('SELECT * FROM daily WHERE day=?', (day,))}
                live = {r['site']: dict(r) for r in db.execute('SELECT * FROM samples WHERE time=?', (last,))}
                samples = [dict(r) for r in db.execute('SELECT * FROM samples WHERE time>=? ORDER BY time,site', (now - RETENTION,))]
                tasks = [dict(r) for r in db.execute('SELECT * FROM tasks ORDER BY last_seen DESC, ul_speed DESC LIMIT 300')]
            sites = []
            for key, spec in SPECS.items():
                sites.append(dict(key=key, name=spec[0],
                    download_speed=live.get(key, {}).get('download', 0),
                    upload_speed=live.get(key, {}).get('upload', 0),
                    tasks=live.get(key, {}).get('tasks', 0),
                    today_download=daily.get(key, {}).get('download', 0),
                    today_upload=daily.get(key, {}).get('upload', 0),
                    total_download=totals.get(key, {}).get('download', 0),
                    total_upload=totals.get(key, {}).get('upload', 0)))
            return dict(started=int(meta['started']), last=last, stale=now-last > 90,
                        sites=sites, samples=samples, tasks=tasks)
        finally:
            db.close()


def chart(samples, site=None):
    """Two-minute bins; missing observations stay gaps, never invented zero traffic."""
    grouped = {}
    for row in samples:
        if site is None or row['site'] == site:
            values = grouped.setdefault(row['time'], [0, 0])
            values[0] += row['download']
            values[1] += row['upload']
    bins = {}
    for timestamp, values in grouped.items():
        bins.setdefault(timestamp // 120 * 120, []).append(values)
    series = [[], []]
    if bins:
        for timestamp in range(min(bins), max(bins) + 120, 120):
            values = bins.get(timestamp)
            for index in (0, 1):
                value = round(sum(v[index] for v in values) / len(values) / MIB, 3) if values else None
                series[index].append([timestamp * 1000, value])
    return dict(component='VApexChart', props=dict(type='line', height=260,
        options=dict(chart=dict(type='line', animations=dict(enabled=False), toolbar=dict(show=True)),
                     colors=['#26a69a', '#5c6bc0'], stroke=dict(width=2, curve='straight'),
                     dataLabels=dict(enabled=False), noData=dict(text='等待采样数据'),
                     xaxis=dict(type='datetime', labels=dict(datetimeUTC=False)),
                     yaxis=dict(min=0, decimalsInFloat=2, title=dict(text='MiB/s')),
                     tooltip=dict(x=dict(format='MM-dd HH:mm')), legend=dict(position='top')),
        series=[dict(name='下载', data=series[0]), dict(name='上传', data=series[1])]))


def page(data, now=None):
    """Native MP components only; no scripts, private URLs or custom mutating API."""
    if not data:
        return [dict(component='VAlert', props=dict(type='info', variant='tonal'), text='速度统计等待首次采样（约30秒）。')]
    now = int(time.time() if now is None else now)
    stamp = datetime.fromtimestamp(data['last'], TZ).strftime('%m-%d %H:%M:%S')
    down = sum(s['download_speed'] for s in data['sites'])
    up = sum(s['upload_speed'] for s in data['sites'])
    metrics = [('累计上传', 'total_upload'), ('累计下载', 'total_download'),
               ('今日上传', 'today_upload'), ('今日下载', 'today_download')]
    cards = [dict(component='VCol', props=dict(cols=6, md=3), content=[
        dict(component='VCard', props=dict(variant='tonal'), content=[
            dict(component='VCardText', text=title),
            dict(component='VCardText', props={'class': 'text-h5 pt-0'},
                 text=size(sum(s[field] for s in data['sites'])))])]) for title, field in metrics]
    result = [dict(component='VCard', props=dict(variant='outlined', title='家庭刷流流量统计'), content=[
        dict(component='VCardText', content=[dict(component='VRow', content=cards)]),
        dict(component='VCardText', text='汇总所有受管站点，已关闭站点和已回收任务的已记录流量仍计入累计。今日按北京时间统计，每30秒采样；点击下方“刷新统计”更新。'),
    ]), dict(component='VCard', props=dict(variant='outlined', title='家庭刷流速度'), content=[
        dict(component='VCardText', text=f'下载 {size(down, True)}  ·  上传 {size(up, True)}  ·  采样 {stamp}（北京时间）'),
        chart(data['samples']),
        dict(component='VCardText', text='仅本插件精确登记任务；每30秒采样，曲线保留24小时、按2分钟均速展示。刷新此页查看最新数据；缺测显示断点。'),
        dict(component='VBtn', props=dict(variant='tonal', prependIcon='mdi-refresh'), text='刷新统计',
             events=dict(click=dict(api='plugin/page/HomeBrush', method='GET'))),
    ])]
    if data['stale']:
        result.append(dict(component='VAlert', props=dict(type='warning', variant='tonal'), text='采样已超过90秒未更新；以下是上次数据，不代表当前实时速度。'))
    headers = [dict(title=title, key=key) for title, key in (
        ('站点 / Tracker', 'name'), ('当前任务', 'tasks'), ('下载速度', 'down'), ('上传速度', 'up'),
        ('今日下载增量', 'today_down'), ('今日上传增量', 'today_up'), ('累计已知下载', 'total_down'), ('累计已知上传', 'total_up'))]
    items = [dict(name=s['name'], tasks=s['tasks'], down=size(s['download_speed'], True),
                  up=size(s['upload_speed'], True), today_down=size(s['today_download']),
                  today_up=size(s['today_upload']), total_down=size(s['total_download']), total_up=size(s['total_upload']))
             for s in data['sites'] if s['tasks'] or s['total_download'] or s['total_upload']]
    result += [dict(component='VDataTable', props=dict(headers=headers, items=items, itemsPerPage=5)),
        dict(component='VAlert', props=dict(type='info', variant='tonal'), text=
             '今日流量从启用统计后按qB计数差值累加（北京时间），不补算启用前今日流量。累计已知流量包含首次采样时现存任务的已有累计，回收后保留；它不等于站点结算流量。历史已删任务无法补回。')]
    panels = []
    task_headers = [dict(title=title, key=key) for title, key in (
        ('资源', 'title'), ('状态', 'state'), ('进度', 'progress'), ('下载', 'down'), ('上传', 'up'),
        ('累计下载', 'total_down'), ('累计上传', 'total_up'))]
    for s in data['sites']:
        if not s['tasks'] and not s['total_download'] and not s['total_upload']:
            continue
        tasks = []
        for task in data['tasks']:
            if task['site'] != s['key']:
                continue
            current = task['last_seen'] // SAMPLE_SECONDS * SAMPLE_SECONDS == data['last']
            state = {'downloading':'下载中', 'stalledDL':'下载停滞', 'uploading':'上传中',
                     'stalledUP':'做种待连接', 'stoppedDL':'下载已暂停', 'pausedDL':'下载已暂停',
                     'stoppedUP':'做种已暂停', 'pausedUP':'做种已暂停', 'checkingDL':'校验中',
                     'checkingUP':'校验中', 'queuedDL':'等待下载', 'queuedUP':'等待做种',
                     'missingFiles':'文件缺失', 'error':'错误', 'moving':'移动中'}.get(task['state'], task['state'])
            tasks.append(dict(title=task['title'], state=state if current else '历史记录（当前未匹配）',
                progress=f"{task['progress'] * 100:.1f}%", down=size(task['dl_speed'], True) if current else '—',
                up=size(task['ul_speed'], True) if current else '—', total_down=size(task['known_dl']), total_up=size(task['known_ul'])))
        panels.append(dict(component='VExpansionPanel', content=[
            dict(component='VExpansionPanelTitle', text=s['name'] + ' · 速度及单种明细'),
            dict(component='VExpansionPanelText', content=[chart(data['samples'], s['key']),
                dict(component='VDataTable', props=dict(headers=task_headers, items=tasks, itemsPerPage=10))])]))
    result.append(dict(component='VExpansionPanels', props=dict(multiple=True), content=panels))
    return result
