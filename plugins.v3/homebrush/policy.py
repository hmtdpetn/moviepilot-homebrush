"""Family-only policies. No credentials, transport, browser or downloader calls."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone, timedelta
from urllib.parse import urlparse, parse_qs
import math
import re

GB = 1_000_000_000
TZ = timezone(timedelta(hours=8))
DOLBY_API_BASE = 'https://www.uhddolby.com/api/v1'
DOLBY_API_SEARCH = DOLBY_API_BASE + '/torrent/search'


class GuardError(RuntimeError):
    """A known safety precondition failed; messages never contain private URLs."""


SPECS = {
    'hdsky': ('天空', ('hdsky.me', 'hdsky.my'), 40, 3, 2),
    'hhclub': ('憨憨', ('hhanclub.net',), 20, 5, 2),
    'hdhome': ('家园', ('hdhome.org',), 20, 3, 2),
    'audiences': ('观众', ('audiences.me',), 60, 3, 2),
    'hddolby': ('高清杜比', ('www.uhddolby.com', 'www.hddolby.com'), 90, 10, 2),
}

# Display names need not equal the user's established downloader categories.
CATEGORIES = {key: spec[0] for key, spec in SPECS.items()}
CATEGORIES['hddolby'] = '杜比'


def number(value, low, high, name, integer=False):
    """Validate UI numeric values without accepting bool, NaN or infinity."""
    if isinstance(value, bool):
        raise GuardError(name + '无效')
    try:
        n = float(value)
    except (ValueError, TypeError):
        raise GuardError(name + '无效') from None
    if not math.isfinite(n) or not low <= n <= high or (integer and not n.is_integer()):
        raise GuardError(name + '超出范围')
    return int(n) if integer else n


def stamp(text):
    """Only absolute, round-trip-valid UTC+8 site timestamps are trusted."""
    if not isinstance(text, str) or not re.fullmatch(r'\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d', text.strip()):
        raise GuardError('缺少明确绝对截止时间')
    try:
        return datetime.strptime(text.strip().replace('T', ' '), '%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ).timestamp()
    except ValueError:
        raise GuardError('日期无效') from None


def checked_url(url, site, paths=None):
    """Constrain HTTPS URLs to exactly this site's hosts, not suffix matches."""
    p = urlparse(str(url or ''))
    if (site not in SPECS or p.scheme != 'https' or p.hostname not in SPECS[site][1]
            or p.username or p.password or p.port or p.fragment or (paths and p.path not in paths)):
        raise GuardError('站点地址不符合访问边界')
    return p


def torrent_id(url, site):
    """Require a single positive torrent ID on a known site's detail/download URL."""
    p = checked_url(url, site, {'/details.php', '/download.php'})
    ids = parse_qs(p.query).get('id', [])
    if len(ids) != 1 or not re.fullmatch('[1-9][0-9]*', ids[0]):
        raise GuardError('种子ID不明确')
    return ids[0]


@dataclass(frozen=True)
class Task:
    """One station's independent schedule and admission limits."""
    key: str
    enabled: bool = False
    site_id: int = 0
    interval: int = 40
    poll_minutes: int = 3
    max_downloads: int = 1
    min_gb: float = 3
    max_gb: float = 30
    before_minutes: int = 30


def defaults():
    """Disabled, secret-free UI defaults preserve the four established policies."""
    c = dict(enabled=False, downloader='', budget_gb=200, reserve_gb=5, legacy_reserved_gb=0,
             root='/downloads/mp-brush', category_tag='vertex', upload_gate_kib=2048,
             stalled_minutes=20,
             cutover_confirmed=False, iyuu_exclusion_confirmed=False,
             dolby_contract_confirmed=False, dolby_other_jobs_disabled=False)
    for key, (_, _, interval, poll, count) in SPECS.items():
        for field, value in asdict(Task(key, interval=interval, poll_minutes=poll, max_downloads=count)).items():
            if field != 'key':
                c[key + '_' + field] = value
    c['audiences_min_gb'] = 1  # Preserves the actual NAS Vertex setting.
    return c


def parse_config(raw):
    """Validate new drafts; malformed settings never silently become unlimited."""
    c = {**defaults(), **(raw or {})}
    for field in ('enabled', 'cutover_confirmed', 'iyuu_exclusion_confirmed', 'dolby_contract_confirmed', 'dolby_other_jobs_disabled'):
        if type(c[field]) is not bool:
            raise GuardError('开关须为布尔值')
    c['budget_gb'] = number(c['budget_gb'], 1, 1_000_000, '共享预算', True)
    c['reserve_gb'] = number(c['reserve_gb'], 1, 1000, '物理余量')
    c['legacy_reserved_gb'] = number(c['legacy_reserved_gb'], 0, 1_000_000, '旧任务保留占用')
    c['upload_gate_kib'] = number(c['upload_gate_kib'], 0, 1_000_000, '上行准入阈值')
    c['stalled_minutes'] = number(c['stalled_minutes'], 0, 10080, '无下载速度清理时长', True)
    if (not re.fullmatch(r'/downloads/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?', c['root']) or
            any(x in {'.', '..', 'complete', 'imcomplete', 'incomplete'} for x in c['root'].split('/')[2:])):
        raise GuardError('请使用/downloads下独立刷流根目录')
    if c['category_tag'] != 'vertex':
        raise GuardError('家庭任务保留vertex标签；任务归属不依赖此标签')
    tasks = []
    for key in SPECS:
        values = {field: c[key + '_' + field] for field in Task.__dataclass_fields__ if field != 'key'}
        if type(values['enabled']) is not bool:
            raise GuardError('站点开关无效')
        for name, lo, hi in [('site_id', 0, 1_000_000), ('interval', 1, 3600),
                             ('poll_minutes', 1, 1440), ('max_downloads', 1, 10), ('before_minutes', 5, 180)]:
            values[name] = number(values[name], lo, hi, name, True)
        values['min_gb'] = number(values['min_gb'], 1, 500, '最小体积')
        values['max_gb'] = number(values['max_gb'], values['min_gb'], 500, '最大体积')
        if key == 'hhclub' and values['poll_minutes'] < 5:
            raise GuardError('憨憨RSS至少间隔5分钟')
        if key == 'hddolby' and values['interval'] < 73:
            raise GuardError('杜比请求间隔至少73秒，另有滚动小时上限')
        tasks.append(Task(key=key, **values))
    if c['enabled'] and (not c['downloader'] or not c['cutover_confirmed'] or not c['iyuu_exclusion_confirmed']):
        raise GuardError('需选择现有qB、确认旧刷流已停新增及IYUU目录排除')
    return c, tasks
