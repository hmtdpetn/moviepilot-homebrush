"""Reuse MP's native Dolby request recipe without changing the host module.

Only the family plugin constructs this subclass. Raw API fields are retained for
strict HR/promotion validation instead of relying on TorrentInfo's false default.
No module monkey patch, alternate web client or browser fallback is installed.
"""
from app.modules.indexer.spider.hddolby import HddolbySpider
from .policy import GuardError, DOLBY_API_BASE


class GuardedHddolbySpider(HddolbySpider):
    """Version-bound native spider with a mandatory injected policy transport."""
    family_api_transport_supported = True

    def __init__(self, site):
        # Use the verified website API, even when inactive sites have no native
        # indexer metadata or a cached indexer still names the old api. host.
        super().__init__({**site, 'api_url': DOLBY_API_BASE})
        self.family_request = None
        self.family_raw_results = []

    def search(self, keyword, mtype=None, page=0, cat=None):
        """Use MP's exact API parameters and key, with no implicit HTTP path."""
        params_fn = getattr(self, '_HddolbySpider__get_params', None)
        process_fn = getattr(self, '_HddolbySpider__process_response', None)
        if not callable(self.family_request) or not callable(params_fn) or not callable(process_fn):
            raise GuardError('MP杜比适配版本不兼容，停止请求')
        params = params_fn(keyword, mtype, page, cat)
        response = self.family_request(self._searchurl, {
            'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*',
            'x-api-key': self._apikey}, params)
        try:
            body = response.json()
            if not isinstance(body, dict) or body.get('error') or not isinstance(body.get('data'), list):
                raise GuardError('杜比API业务响应无效')
            self.family_raw_results = body['data']
        except (ValueError, TypeError):
            raise GuardError('杜比API未返回有效JSON') from None
        return process_fn(response)

    async def async_search(self, *args, **kwargs):
        """An unguarded alternate request path must never silently run."""
        raise GuardError('家庭杜比只使用受控同步API路径')
