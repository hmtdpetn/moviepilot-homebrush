"""Explicit qB API bridge; do not instantiate/reconfigure MP's qB wrapper.

Only newly journaled exact hashes can reach add/start/stop/delete in Engine.
No qB global preferences, cookies, categories, trackers or old tasks are modified.
"""
from .policy import GuardError


class QbPort:
    """Use the connected client's native API, preserving per-add stopped paths."""

    def __init__(self, client):
        self.client = client

    def snapshot(self):
        """Return independent dicts; unknown fields remain unknown, not defaults."""
        return [dict(t) for t in self.client.torrents_info()]

    def statistics_snapshot(self):
        """Read candidate tagged rows only; caller must still verify ledger identity."""
        return [dict(t) for t in self.client.torrents_info(tag='vertex')]

    def files(self, hash_value):
        """Exact name/size manifest in the torrent's canonical file order."""
        return [dict(path=f['name'], size=int(f['size'])) for f in self.client.torrents_files(torrent_hash=hash_value)]

    def free_space(self):
        """Read existing qB main data without changing preferences."""
        return int(self.client.sync_maindata()['server_state']['free_space_on_disk'])

    def upload_speed(self):
        """Whole downloader upload is the conservative no-new-admission signal."""
        return int(self.client.transfer_info()['up_info_speed'])

    def add_stopped(self, content, row):
        """Pass bytes, never a private tracker URL or Cookie to downloader."""
        # qB v4 uses paused, v5 stopped. Both flags are sent to the native API;
        # the supported one applies, and Engine independently confirms stopping.
        result = self.client.torrents_add(torrent_files=content,
            save_path=row['save_path'], download_path=row['download_path'],
            use_download_path=True, use_auto_torrent_management=False,
            is_paused=True, is_stopped=True, category=row['category'],
            tags=['vertex'], is_skip_checking=False)
        if not (isinstance(result, str) and result.strip().lower() in {'ok.', 'ok'}) and not (
                isinstance(result, dict) and (result.get('success_count') or result.get('pending_count'))):
            raise GuardError('qB添加响应不明确，保留预留不重发')

    def pause(self, hash_value):
        """Use API-version-specific stop endpoint; no exception-driven retry."""
        if self._v5():
            self.client.torrents_stop(torrent_hashes=hash_value)
        else:
            self.client.torrents_pause(torrent_hashes=hash_value)

    def resume(self, hash_value):
        """Start only immediately after a successfully bound new admission."""
        if self._v5():
            self.client.torrents_start(torrent_hashes=hash_value)
        else:
            self.client.torrents_resume(torrent_hashes=hash_value)

    def delete(self, hash_value):
        """Caller verifies exact ownership and exclusive complete or stopped partial files."""
        self.client.torrents_delete(torrent_hashes=hash_value, delete_files=True)

    def _v5(self):
        """Read software version once per operation; unknown version blocks it."""
        version = str(self.client.app_version()).lstrip('v').split('.')[0]
        if version not in {'4', '5'}:
            raise GuardError('未验证的qB版本')
        return version == '5'
