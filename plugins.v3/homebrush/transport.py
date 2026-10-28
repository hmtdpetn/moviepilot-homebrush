"""HTTP policy for this plugin only. Dolby has no HTML/browser/Cookie route.

The sender is injected for offline tests. The MP sender uses MP RequestUtils
with an isolated session, TLS verification, no redirects, no automatic retry,
and an explicit suppressed User-Agent. No browser helper is imported anywhere.
"""
from urllib.parse import urlparse, parse_qs, urljoin
from threading import Lock
import time
from .policy import SPECS, GuardError, checked_url, DOLBY_API_SEARCH
from .parsers import parse_detail, parse_rss, dolby_candidates


class Access:
    """Persisted per-station response-end spacing and Dolby rolling hour budget."""

    def __init__(self, journal, sender, now=time.time, wait=time.sleep, active=lambda: True, heartbeat=lambda: None):
        self.j, self.sender, self.now, self.wait, self.active = journal, sender, now, wait, active
        self.lock = Lock()
        self.heartbeat = heartbeat

    def request(self, task, method, url, headers=None, payload=None, kind='detail'):
        """Validate before any send; a challenge never triggers browser fallback."""
        headers = dict(headers or {})
        method = method.upper()
        if task.key == 'hddolby':
            p = urlparse(url)
            if (p.scheme != 'https' or p.username or p.password or p.port or p.fragment
                    or any(k.lower() in {'cookie', 'user-agent', 'referer', 'authorization'} and v
                           for k, v in headers.items())):
                raise GuardError('杜比禁止Cookie、UA、模拟登录或不明确地址')
            api = kind == 'api' and method == 'POST' and url == DOLBY_API_SEARCH
            token = parse_qs(p.query).get('downhash', [])
            download = (kind == 'torrent' and method == 'GET' and p.hostname in SPECS['hddolby'][1]
                        and p.path == '/download.php' and len(token) == 1 and token[0])
            if not (api or download):
                raise GuardError('杜比只允许MP API搜索和凭据取种，不访问网页或RSS')
            if api and (set(k.lower() for k in headers) - {'x-api-key', 'content-type', 'accept'}):
                raise GuardError('杜比存在额外自定义请求头')
        else:
            paths = {'rss': {'/torrentrss.php', '/rss.php'}, 'detail': {'/details.php'},
                     'torrent': {'/download.php'}}
            if method != 'GET' or kind not in paths:
                raise GuardError('家庭站点仅允许RSS、详情及取种GET')
            checked_url(url, task.key, paths[kind])
            if kind == 'rss' and any(k.lower() == 'cookie' and v for k, v in headers.items()):
                raise GuardError('RSS不携带Cookie')
        with self.lock:
            gate = self.j.data['http'].setdefault(task.key, dict(last_end=self.now(), attempts=[], blocked=False))
            if gate.get('blocked'):
                raise GuardError('站点因拒绝或验证已锁定，需人工处理')
            limited = task.key == 'hddolby' or kind != 'rss'
            if limited:
                while self.now() < gate['last_end'] + task.interval:
                    self.heartbeat()
                    if not self.active():
                        raise GuardError('请求等待已取消')
                    self.wait(min(1, gate['last_end'] + task.interval - self.now()))
            if not self.active():
                raise GuardError('请求已取消')
            self.heartbeat()
            if task.key == 'hddolby':
                gate['attempts'] = [t for t in gate['attempts'] if self.now() - t < 3600]
                # 40 leaves room below the site's 50/h ceiling; all requests by
                # this plugin (API and torrent) share it. Other MP features must
                # stay off for Dolby; no claim of controlling external tools.
                if len(gate['attempts']) >= 40:
                    raise GuardError('杜比滚动小时请求预算已满')
                gate['attempts'].append(self.now())
            gate['last_end'] = self.now()
            self.j.save()
            try:
                response = self.sender(method, url, headers, payload)
            except Exception:
                raise GuardError('请求失败，不自动重试') from None
            finally:
                gate['last_end'] = self.now()
                self.j.save()
                self.heartbeat()
            if response is None:
                raise GuardError('没有有效响应，不自动重试')
            status = response.status_code
            body = response.content
            if status in {401, 403, 429} or (b'<html' in body[:2000].lower() and
                    any(x in body[:65536].lower() for x in [b'challenge-platform', b'just a moment', b'jschl-answer'])):
                gate['blocked'] = True
                self.j.save()
                raise GuardError('站点拒绝或要求验证，停止访问')
            if status in {301, 302, 303, 307, 308}:
                # Do not follow even same-site redirects implicitly. This is a
                # conservative stop, not a way around the request budget.
                raise GuardError('重定向已停止，需人工核对域名或链接')
            if status != 200 or len(body) > 8 * 1024 * 1024:
                raise GuardError('响应状态或体积异常')
            if task.key == 'hddolby' and kind == 'api' and body.lstrip().startswith(b'<'):
                raise GuardError('杜比API返回页面，不回退网页登录')
            return response


class MpSender:
    """An isolated MP transport call; never inherits site Cookie or browser state."""

    def __call__(self, method, url, headers, payload):
        from app.sdk.network import RequestUtils
        from requests import Session
        from requests.exceptions import RequestException
        from requests.adapters import HTTPAdapter
        from urllib3.util import SKIP_HEADER
        # requests and urllib3 can each synthesize a UA; SKIP_HEADER suppresses
        # the wire header, rather than impersonating a browser or sending "".
        class SingleAttemptSession(Session):
            """Bypass MP's exception-triggered GET retry and correlation extras."""
            def request(self, method, url, **kwargs):
                allowed = {'user-agent', 'content-type', 'accept', 'x-api-key', 'cookie'}
                kwargs['headers'] = {k: v for k, v in kwargs.get('headers', {}).items() if k.lower() in allowed}
                kwargs['headers']['User-Agent'] = SKIP_HEADER
                try:
                    return super().request(method, url, **kwargs)
                except RequestException:
                    # GuardError is intentionally not a requests exception, so
                    # RequestUtils cannot issue its implicit session GET retry.
                    raise GuardError('HTTP请求失败，不重试或回退') from None
        with SingleAttemptSession() as session:
            session.headers.clear()
            session.trust_env = False
            session.mount('https://', HTTPAdapter(max_retries=0))
            request_headers = {'User-Agent': SKIP_HEADER, **headers}
            client = RequestUtils(session=session, headers=request_headers, timeout=20, verify=True)
            response = client.request(method, url, json=payload if payload is not None else None,
                                      allow_redirects=False, raise_exception=True)
            if response is not None:
                if response.history or response.url != url:
                    response.close()
                    raise GuardError('响应地址改变，停止访问')
                # No redirect, Cookie jar inheritance, or second call is possible.
                response.content
                response.close()
            return response


class Source:
    """Five station sources. Cookies are read from existing MP settings only."""

    def __init__(self, config, access, site_lookup, dolby_factory=None):
        self.c, self.access, self.lookup = config, access, site_lookup
        self.dolby_factory = dolby_factory

    def site(self, task):
        """Reject wrong selected site IDs and any Dolby browser/auth configuration."""
        site = self.lookup(task.site_id)
        if not site or not isinstance(site, dict):
            raise GuardError('请在MP中选择已配置的对应站点')
        domain = site.get('domain') or site.get('url')
        checked_url(domain, task.key)
        if task.key == 'hddolby':
            for k in ('cookie', 'ua', 'headers', 'header', 'browser', 'browser_emulation', 'render'):
                if site.get(k):
                    raise GuardError('杜比配置必须留空Cookie、UA及自定义头并关闭浏览器仿真')
            if not site.get('apikey'):
                raise GuardError('杜比缺少RSSkey/API Key')
            if not self.c['dolby_contract_confirmed']:
                raise GuardError('杜比API真实字段尚未核对，默认停用')
            if not self.c['dolby_other_jobs_disabled']:
                raise GuardError('需确认杜比其他自动任务均关闭，不能分别叠加请求额度')
        return {**site, 'domain': domain.rstrip('/') + '/'}

    def discover(self, task):
        """Four feeds do not auto-renew; Dolby exclusively calls native MP spider."""
        site = self.site(task)
        if task.key == 'hddolby':
            if self.dolby_factory is None:
                from .dolby import GuardedHddolbySpider
                factory = GuardedHddolbySpider
            else:
                factory = self.dolby_factory
            spider = factory(site)
            if not getattr(spider, 'family_api_transport_supported', False):
                raise GuardError('MP杜比适配缺少受控传输能力，不降级请求')
            def send(url, headers, params):
                return self.access.request(task, 'POST', url, headers=headers, payload=params, kind='api')
            spider.family_request = send
            failed, _ = spider.search(keyword='')
            if failed:
                raise GuardError('MP杜比API查询失败')
            return dolby_candidates(spider.family_raw_results, site['domain'])
        rss = site.get('rss')
        response = self.access.request(task, 'GET', rss, kind='rss')
        return parse_rss(response.content, task.key, site['domain'])

    def verify(self, task, candidate):
        """No live response is requested twice just to read HR or deadline."""
        if task.key == 'hddolby':
            self.site(task)
            return candidate
        site = self.site(task)
        if not site.get('cookie'):
            raise GuardError('站点缺少Cookie')
        response = self.access.request(task, 'GET', candidate.detail,
                                       headers={'Cookie': site['cookie']}, kind='detail')
        return parse_detail(response.content, candidate)

    def download(self, task, candidate):
        """Fetch the torrent with the same queue; never forward a URL to qB."""
        site = self.site(task)
        headers = {} if task.key == 'hddolby' else {'Cookie': site.get('cookie', '')}
        response = self.access.request(task, 'GET', candidate.download, headers=headers, kind='torrent')
        return response.content
