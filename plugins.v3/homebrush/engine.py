"""Durable family admission, expiry pause and demand-driven completed-only recycling.

Ports are injected: this module cannot access a PT site or instantiate a downloader.
Only the journal/feed-control state is written directly; payload deletion is a
precise qB operation after a fresh identity, manifest, link and sharing check.
"""
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
import json
import math
import os
import re
import stat
import threading
import time
import uuid

from .parsers import metainfo
from .policy import GB, GuardError, SPECS, CATEGORIES

RUN_LOCK = threading.RLock()
FEED_LOCK = threading.RLock()


@contextmanager
def process_lock(path, blocking=False):
    """Cross-process OS lock; crashes release ownership without deleting a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = open(path, 'a+b')
    try:
        if os.name == 'nt':
            import msvcrt
            if not path.stat().st_size:
                stream.write(b'0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        stream.close()


def atomic_json(path, data):
    """Small private-state replacement; callers serialize writes to each file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        if os.name != 'nt':
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        if tmp.exists():
            tmp.unlink()


class Journal:
    """Atomic write-ahead journal. Bad/corrupt state fails closed, never resets."""

    def __init__(self, path):
        self.path = Path(path)
        self.reload()

    def reload(self):
        """Load the latest generation while the caller owns the process lock."""
        if self.path.is_symlink():
            raise GuardError('账本不能是符号链接')
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text('utf-8'))
                assert data['version'] == 1 and isinstance(data['records'], dict)
                assert isinstance(data['feeds'], dict) and isinstance(data['http'], dict)
                assert re.fullmatch('[a-f0-9]{32}', data['owner'])
                for key, row in data['records'].items():
                    assert key == row['hash'] and re.fullmatch('[a-f0-9]{40}', key)
                    assert row['site'] in SPECS and type(row['size']) is int and row['size'] > 0
                    assert row['phase'] in {'pending', 'bound', 'deleting', 'removed'}
                    identity_version = row.get('identity_version', 1)
                    assert type(identity_version) is int and identity_version in {1, 2}
                    if identity_version == 2:
                        assert row['owner_id'] == data['owner']
                    else:
                        assert row['owner_tag'] == 'homebrush:' + data['owner']
                    assert row['downloader'] and row['root'].startswith('/downloads/')
                    assert row['save_path'] == row['root'] + '/complete/' + key
                    assert row['download_path'] == row['root'] + '/incomplete/' + key
                    assert row['pause_at'] < row['deadline'] and isinstance(row['files'], list)
                    for f in row['files']:
                        assert isinstance(f['path'], str) and f['path'] and '\\' not in f['path']
                        assert not f['path'].startswith('/') and all(p not in {'', '.', '..'} for p in f['path'].split('/'))
                        assert type(f['size']) is int and f['size'] >= 0
                    assert sum(f['size'] for f in row['files']) == row['size']
                    if 'stall_watch' in row:
                        watch = row['stall_watch']
                        assert set(watch) == {'since', 'last', 'downloaded', 'remaining'}
                        assert all(type(watch[k]) in (int, float) and math.isfinite(watch[k]) and watch[k] >= 0 for k in ('since', 'last'))
                        assert watch['since'] <= watch['last']
                        assert type(watch['downloaded']) is int and watch['downloaded'] >= 0
                        assert type(watch['remaining']) is int and watch['remaining'] > 0
                    if 'stall_cleanup_hold' in row:
                        assert type(row['stall_cleanup_hold']) is bool
                self.data = data
            except (AssertionError, ValueError, TypeError, KeyError, OSError):
                raise GuardError('账本异常，停止新增和回收；不可清空后接管') from None
        else:
            self.data = dict(version=1, owner=uuid.uuid4().hex, records={}, feeds={}, http={}, events=[])

    def save(self):
        """Persist before starting or deleting; an unknown acknowledgement stays reserved."""
        atomic_json(self.path, self.data)

    def event(self, kind, site, **safe_fields):
        """Only deliberate safe fields are logged; no URL, token, Cookie or exception text."""
        self.data['events'] = (self.data['events'] + [dict(time=time.time(), kind=kind, site=site, **safe_fields)])[-300:]
        self.save()


class FeedControl:
    """Persist only real activation/source changes, outside the long-running feed lock.

    Config saves can record off/on transitions even when no scheduler is running
    or an old HTTP request is still in flight. Routine limits do not change epochs.
    """

    def __init__(self, journal):
        # A brand-new disabled install has not yet run a tick. Persist its empty
        # owner once before creating another owner-bound state file.
        with FEED_LOCK:
            if not journal.path.exists():
                journal.save()
        self.path = journal.path.with_name('feed-control.json')
        self.owner = journal.data['owner']

    def read(self):
        try:
            assert not self.path.is_symlink() and self.path.stat().st_size < 65536
            data = json.loads(self.path.read_text('utf-8'))
            assert data['version'] == 1 and data['owner'] == self.owner
            assert set(data['sites']) == set(SPECS)
            for value in data['sites'].values():
                assert type(value['enabled']) is bool
                assert type(value['site_id']) is int and value['site_id'] >= 0
                assert type(value['generation']) is int and value['generation'] >= 0
            return data
        except (AssertionError, ValueError, TypeError, KeyError, OSError):
            raise GuardError('RSS配置状态异常，停止新增；不清空历史基准') from None

    def configure(self, config, tasks, journal_data):
        """Short lock only: never wait for a PT request or write the task journal."""
        with FEED_LOCK, process_lock(str(self.path) + '.lock', blocking=True):
            if self.path.is_symlink():
                raise GuardError('RSS配置状态不能是符号链接')
            if self.path.exists():
                data = self.read()
            else:
                old = journal_data.get('last_config', {})
                data = dict(version=1, owner=self.owner, sites={
                    key:dict(enabled=bool(old.get('enabled') and old.get(key + '_enabled')),
                             site_id=int(old.get(key + '_site_id', 0)), generation=0)
                    for key in SPECS})
            before = deepcopy(data)
            for task in tasks:
                value = data['sites'][task.key]
                enabled = bool(config['enabled'] and task.enabled)
                if value['enabled'] != enabled or value['site_id'] != task.site_id:
                    value['generation'] += 1
                value.update(enabled=enabled, site_id=task.site_id)
            if data != before or not self.path.exists():
                atomic_json(self.path, data)
            return {key:value['generation'] for key,value in data['sites'].items()}


def stopped(row):
    """qB 4/5 paused and stopped names are both supported."""
    return str(row.get('state', '')).lower() in {'pauseddl', 'pausedup', 'stoppeddl', 'stoppedup'}


def complete(row):
    """Reject transient checking/moving/error state even at apparent 100%."""
    return (float(row.get('progress', 0)) >= 1 and int(row.get('amount_left', -1)) == 0
            and str(row.get('state', '')).lower() in {'uploading', 'stalledup', 'queuedup', 'forcedup', 'pausedup', 'stoppedup'})


class Files:
    """Read-only same-path mount inspection; unknown links/sharing stop recycling."""

    def root(self, path):
        """Every path component must be a real directory, not a symlink."""
        p = Path(path)
        for parent in [*reversed(p.parents), p]:
            s = parent.lstat()
            if not stat.S_ISDIR(s.st_mode) or stat.S_ISLNK(s.st_mode):
                raise GuardError('目录挂载或链接无法确认')
        return p

    def absent(self, row):
        """Both complete and temporary trees must be truly absent to release budget."""
        for key in ('save_path', 'download_path'):
            p = Path(row[key])
            if not os.path.lexists(p):
                continue
            try:
                self.root(str(p))
                for base, dirs, files in os.walk(p, followlinks=False):
                    if files:
                        return False
                    for name in dirs:
                        self.root(str(Path(base) / name))
            except (GuardError, OSError):
                return False
        return True

    def prepare(self, row):
        """Never create directories, move old files, or reuse an existing payload."""
        for key in ('complete', 'incomplete'):
            self.root(row['root'] + '/' + key)
        if any(os.path.lexists(row[k]) for k in ('save_path', 'download_path')):
            raise GuardError('候选路径已有内容，不覆盖或复用')

    def exclusive(self, row, torrents):
        """Require exact tree, regular single-link files, and no other qB path overlap."""
        expected = {f['path']: f['size'] for f in row['files']}
        self.root(row['save_path'])
        if not self.absent({'save_path': row['download_path'], 'download_path': row['download_path']}):
            raise GuardError('临时目录仍有内容，拒绝回收')
        roots = [Path(row['save_path']), Path(row['download_path'])]
        for torrent in torrents:
            if torrent.get('hash') == row['hash']:
                continue
            for field in ('save_path', 'download_path', 'content_path'):
                other = torrent.get(field)
                if not other:
                    if field == 'save_path':
                        raise GuardError('其他任务路径未知，拒绝回收')
                    continue
                p = Path(other)
                for root in roots:
                    if p == root or p in root.parents or root in p.parents:
                        raise GuardError('其他任务共用路径，拒绝回收')
        found = {}
        for base, dirs, files in os.walk(row['save_path'], followlinks=False):
            for name in dirs:
                self.root(str(Path(base) / name))
            for name in files:
                p = Path(base) / name
                s = p.lstat()
                if not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or p.is_symlink():
                    raise GuardError('文件共用或链接，拒绝回收')
                rel = p.relative_to(row['save_path']).as_posix()
                found[rel] = s.st_size
        if found != expected:
            raise GuardError('实际文件清单或大小不符')

    def exclusive_stalled(self, row, torrents):
        """Accept only known partial payloads under the two private hash roots.

        Partial files may be sparse/preallocated or use qB's .!qB suffix. Unknown
        partfiles/extra files, duplicate aliases, sharing and links fail closed.
        """
        roots = [Path(row['save_path']), Path(row['download_path'])]
        for torrent in torrents:
            if torrent.get('hash') == row['hash']:
                continue
            for field in ('save_path', 'download_path', 'content_path'):
                other = torrent.get(field)
                if not other:
                    if field == 'save_path':
                        raise GuardError('其他任务路径未知，拒绝清理')
                    continue
                path = Path(other)
                for root in roots:
                    if path == root or path in root.parents or root in path.parents:
                        raise GuardError('其他任务共用路径，拒绝清理')
        aliases = {}
        for item in row['files']:
            for name in (item['path'], item['path'] + '.!qB'):
                if name in aliases:
                    raise GuardError('临时文件别名冲突，拒绝清理')
                aliases[name] = item
        found = set()
        def unreadable(_error):
            raise GuardError('部分文件目录不能读取，拒绝清理')
        for root in roots:
            if not os.path.lexists(root):
                continue
            self.root(str(root))
            for base, dirs, files in os.walk(root, followlinks=False, onerror=unreadable):
                for name in dirs:
                    self.root(str(Path(base) / name))
                for name in files:
                    path = Path(base) / name
                    info = path.lstat()
                    relative = path.relative_to(root).as_posix()
                    item = aliases.get(relative)
                    if (item is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or path.is_symlink() or info.st_size > item['size'] or item['path'] in found):
                        raise GuardError('部分文件额外内容、共用或大小异常，拒绝清理')
                    found.add(item['path'])


class Engine:
    """One shared downloader, five stations, one decimal-GB reservation pool."""

    def __init__(self, config, tasks, journal, source, qb, files=None, now=time.time, sleep=time.sleep, active=lambda: True,
                 feed_control=None, feed_generations=None):
        self.c, self.tasks, self.j, self.source, self.qb = config, tasks, journal, source, qb
        self.files, self.now, self.sleep, self.active = files or Files(), now, sleep, active
        self.feed_control = feed_control or FeedControl(journal)
        self.feed_generations = (self.feed_control.configure(config, tasks, journal.data)
                                 if feed_control is None else (feed_generations or {}))
        self._last_protection = float('-inf')
        if hasattr(source, 'access'):
            source.access.heartbeat = self.protection_heartbeat

    def protection_heartbeat(self):
        """HTTP queue waits never suspend local expiry protection for minutes."""
        if self.now() - self._last_protection >= 30 and self.records():
            self.check_active()
            self.reconcile()
            self._last_protection = self.now()

    def check_active(self):
        """Recheck cancellation immediately before each downloader mutation."""
        if not self.active():
            raise GuardError('配置已停用或替换')

    def check_feed_active(self, task):
        """Reject results from an old activation/source after an in-flight request."""
        self.check_active()
        value = self.feed_control.read()['sites'][task.key]
        if value['generation'] != self.feed_generations.get(task.key):
            raise GuardError('站点启用状态或来源已变更，等待新配置接续')

    def records(self):
        """Keep pending/deleting/missing data counted until confirmed absent."""
        return [r for r in self.j.data['records'].values() if r['phase'] != 'removed']

    def usage(self):
        """Paused, complete and unknown-ACK reservations all consume the same pool."""
        # Account for old tasks without adopting them or authorizing deletion.
        return math.ceil(self.c.get('legacy_reserved_gb', 0) * GB) + sum(r['size'] for r in self.records())

    def snapshot(self):
        """All-task query is essential to detect unrelated IYUU content sharing."""
        result = self.qb.snapshot()
        if not isinstance(result, list) or any(not isinstance(r, dict) or not r.get('hash') for r in result):
            raise GuardError('下载器完整状态不可用')
        return result

    def matches(self, record, row):
        """Private journal ownership plus exact qB binding; never tag-only adoption.

        Version 1 retains its tag requirement until explicitly migrated.
        Version 2 keeps instance ownership only inside the private journal.
        """
        tags = {tag.strip() for tag in str((row or {}).get('tags', '')).split(',')}
        version = record.get('identity_version', 1)
        if type(version) is not int:
            return False
        if version == 2:
            owned = record.get('owner_id') == self.j.data['owner']
        elif version == 1:
            owned = (record.get('owner_tag') == 'homebrush:' + self.j.data['owner']
                     and record.get('owner_tag') in tags)
        else:
            return False
        return bool(row and row['hash'] == record['hash'] and int(row.get('total_size', -1)) == record['size']
                    and row.get('category') == record['category'] and row.get('added_on') == record.get('added_on')
                    and row.get('save_path', '').rstrip('/') == record['save_path']
                    and row.get('download_path', '').rstrip('/') == record['download_path']
                    and row.get('auto_tmm') is False
                    and owned and 'vertex' in tags)

    def reconcile(self):
        """Pause expired bound tasks even when their station/new admission is off."""
        rows = {r['hash']: r for r in self.snapshot()}
        for r in self.records():
            if r['downloader'] != self.c['downloader']:
                raise GuardError('账本下载器改变，需要单独迁移')
            row = rows.get(r['hash'])
            if row is None:
                self.clear_stall(r)
                if r['phase'] in {'bound', 'deleting'} and self.files.absent(r):
                    r['phase'] = 'removed'
                    self.j.save()
                    if r.get('delete_reason') == 'stalled':
                        self.j.event('stalled_deleted', r['site'], hash=r['hash'], minutes=r['stall_cleanup_minutes'])
                continue
            if r['phase'] == 'pending':
                # Crash recovery binds stopped, exact, freshly-added tasks only;
                # it never resumes them or replays an add with an unknown ACK.
                if self.bindable(r, row):
                    if not stopped(row):
                        self.check_active()
                        self.qb.pause(r['hash'])
                        row = next((x for x in self.snapshot() if x['hash'] == r['hash']), None)
                        if not row or not stopped(row) or not self.bindable(r, row):
                            raise GuardError('未决任务停止尚未确认')
                    r.update(added_on=row['added_on'], phase='bound')
                    self.j.save()
                continue
            if r['phase'] != 'bound' or not self.matches(r, row):
                self.clear_stall(r)
                self.j.event('identity_hold', r['site'], hash=r['hash'])
                continue
            if self.now() >= r['pause_at'] and not complete(row) and not stopped(row):
                fresh = next((x for x in self.snapshot() if x['hash'] == r['hash']), None)
                if not self.matches(r, fresh) or complete(fresh) or stopped(fresh):
                    continue
                self.check_active()
                self.qb.pause(r['hash'])
                fresh = next((x for x in self.snapshot() if x['hash'] == r['hash']), None)
                if not self.matches(r, fresh) or not (stopped(fresh) or complete(fresh)):
                    raise GuardError('截止暂停尚未确认，保留预留并重试')
                self.j.event('deadline_paused', r['site'], hash=r['hash'], deadline=r['deadline'])
                self.clear_stall(r)
            else:
                self.watch_stalled(r, row)

    def clear_stall(self, record):
        if 'stall_watch' in record:
            del record['stall_watch']
            self.j.save()

    @staticmethod
    def no_download(row):
        """A very slow download is progress; only strict zero active download counts."""
        return bool(row and str(row.get('state', '')).lower() in {'downloading', 'stalleddl', 'forceddl'}
                    and type(row.get('downloaded')) is int and row['downloaded'] >= 0
                    and type(row.get('amount_left')) is int and row['amount_left'] > 0
                    and type(row.get('dlspeed')) in (int, float) and row['dlspeed'] == 0
                    and type(row.get('progress')) in (int, float) and 0 <= row['progress'] < 1)

    def watch_stalled(self, record, row):
        """Persist only continuously observed zero transfer; do not backdate old tasks."""
        minutes = self.c.get('stalled_minutes', 20)
        if not minutes or record.get('stall_cleanup_hold') or not self.no_download(row):
            self.clear_stall(record)
            return
        now = self.now()
        old = record.get('stall_watch')
        continuous = bool(old and 0 <= now - old['last'] <= 90
                          and old['downloaded'] == row['downloaded'] and old['remaining'] == row['amount_left'])
        watch = dict(since=old['since'] if continuous else now, last=now,
                     downloaded=row['downloaded'], remaining=row['amount_left'])
        record['stall_watch'] = watch
        self.j.save()
        if now - watch['since'] < minutes * 60:
            return
        # Revalidate transfer and full binding before any task mutation.
        fresh = self.snapshot()
        current = next((x for x in fresh if x['hash'] == record['hash']), None)
        if (not self.matches(record, current) or not self.no_download(current)
                or current['downloaded'] != watch['downloaded'] or current['amount_left'] != watch['remaining']):
            self.clear_stall(record)
            return
        try:
            self.files.exclusive_stalled(record, fresh)
            if self.qb.files(record['hash']) != record['files']:
                raise GuardError('种子文件清单改变，保留任务')
            # Intent is durable before stopping. Any uncertain result holds this
            # record; cleanup never automatically replays an unknown deletion.
            record.update(stall_cleanup_hold=True, stall_cleanup_minutes=minutes)
            self.j.save()
            self.check_active()
            self.qb.pause(record['hash'])
            for _ in range(5):
                fresh = self.snapshot()
                current = next((x for x in fresh if x['hash'] == record['hash']), None)
                if not self.matches(record, current):
                    raise GuardError('停止后的任务身份不能确认，保留')
                if stopped(current):
                    break
                self.sleep(.2)
            if (not stopped(current) or float(current.get('progress', 1)) >= 1
                    or current.get('downloaded') != watch['downloaded']
                    or current.get('amount_left') != watch['remaining']):
                raise GuardError('停止确认期间状态或下载进度改变，保留任务')
            if self.qb.files(record['hash']) != record['files']:
                raise GuardError('停止后的文件清单改变，保留任务')
            self.files.exclusive_stalled(record, fresh)
            self.check_active()
            record.update(phase='deleting', delete_reason='stalled')
            self.clear_stall(record)
            self.j.save()
            self.qb.delete(record['hash'])
            if any(x['hash'] == record['hash'] for x in self.snapshot()) or not self.files.absent(record):
                raise GuardError('删除结果尚未确认，保留预算等待核对')
            record['phase'] = 'removed'
            self.j.event('stalled_deleted', record['site'], hash=record['hash'], minutes=minutes)
        except Exception as error:
            record['stall_cleanup_hold'] = True
            self.clear_stall(record)
            self.j.event('stalled_cleanup_hold', record['site'], hash=record['hash'],
                         reason=str(error) if isinstance(error, GuardError) else type(error).__name__)

    def bindable(self, r, row):
        """Confirm full identity and qB manifest before changing pending to bound."""
        added = row.get('added_on')
        if type(added) is not int or not int(r['prepared']) - 2 <= added <= self.now() + 2:
            return False
        temp = {**r, 'added_on': added}
        return self.matches(temp, row) and self.qb.files(r['hash']) == r['files']

    def seats(self, task):
        """Unknown pending admissions conservatively keep their original station seat."""
        rows = {r['hash']: r for r in self.snapshot()}
        return sum(1 for r in self.records() if r['site'] == task.key and
                   (r['phase'] != 'bound' or r['hash'] not in rows or
                    not (complete(rows[r['hash']]) or stopped(rows[r['hash']]))))

    def room(self, size):
        """Recycle only as needed for this candidate, complete and low upload first."""
        budget = self.c['budget_gb'] * GB
        if self.usage() > budget:
            raise GuardError('预算下调后超用，只停止新增不批量删除')
        if any(r['phase'] in {'pending', 'deleting'} for r in self.records()):
            raise GuardError('存在未决添加或删除，停止新增与扩大回收')
        while self.usage() + size > budget:
            rows = self.snapshot()
            byhash = {r['hash']: r for r in rows}
            possible = [r for r in self.records() if r['phase'] == 'bound' and
                        self.matches(r, byhash.get(r['hash'])) and complete(byhash[r['hash']])]
            possible.sort(key=lambda r: (float(byhash[r['hash']].get('upspeed', 0)), r['prepared']))
            deleted = False
            for r in possible:
                try:
                    self.files.exclusive(r, rows)
                except (GuardError, OSError):
                    continue
                fresh = self.snapshot()
                row = next((x for x in fresh if x['hash'] == r['hash']), None)
                if not self.matches(r, row) or not complete(row) or self.qb.files(r['hash']) != r['files']:
                    continue
                self.files.exclusive(r, fresh)
                self.check_active()
                r['phase'] = 'deleting'
                self.j.save()
                # No automatic retry after a timeout/unknown delete outcome.
                self.qb.delete(r['hash'])
                if any(x['hash'] == r['hash'] for x in self.snapshot()) or not self.files.absent(r):
                    raise GuardError('删除结果或文件释放未确认，停止本轮回收')
                r['phase'] = 'removed'
                self.j.event('reclaimed_complete', r['site'], hash=r['hash'], size=r['size'])
                deleted = True
                break
            if not deleted:
                raise GuardError('共享预算无可安全回收的完整种，停止新增')

    def admit(self, task, candidate):
        """Download once, compute actual hash, reserve then add stopped and bind."""
        checked = self.source.verify(task, candidate)
        if checked.free is not True or checked.hr is not False:
            raise GuardError('不是已确认免费且无HR的种子')
        pause_at = checked.deadline - task.before_minutes * 60
        if pause_at <= self.now():
            raise GuardError('免费余量不足')
        content = self.source.download(task, checked)
        self.check_active()
        hash_value, size, manifest = metainfo(content)
        if not task.min_gb * GB <= size <= task.max_gb * GB or size != checked.size:
            raise GuardError('真实种子体积与筛选或源数据不符')
        if hash_value in self.j.data['records'] or any(x['hash'] == hash_value for x in self.snapshot()):
            raise GuardError('已有hash或历史预留，禁止接管')
        if self.seats(task) >= task.max_downloads or self.now() >= pause_at:
            raise GuardError('下载席位或免费余量已改变')
        r = dict(hash=hash_value, size=size, files=manifest, site=task.key, tid=checked.tid,
                 title=checked.title[:180], phase='pending', downloader=self.c['downloader'],
                 category=CATEGORIES[task.key], root=self.c['root'],
                 save_path=self.c['root'] + '/complete/' + hash_value,
                 download_path=self.c['root'] + '/incomplete/' + hash_value,
                 identity_version=2, owner_id=self.j.data['owner'],
                 deadline=checked.deadline, pause_at=pause_at, prepared=self.now())
        self.files.prepare(r)
        self.room(size)
        if self.qb.free_space() < size + self.c['reserve_gb'] * GB:
            raise GuardError('物理空间不足')
        self.check_active()
        self.j.data['records'][hash_value] = r
        self.j.save()
        if self.now() >= pause_at:
            raise GuardError('保存账本期间已到暂停时间')
        self.qb.add_stopped(content, r)
        for _ in range(10):
            self.check_active()
            row = next((x for x in self.snapshot() if x['hash'] == hash_value), None)
            if row and stopped(row) and self.bindable(r, row):
                r.update(added_on=row['added_on'], phase='bound')
                self.j.save()
                if self.now() < pause_at:
                    self.check_active()
                    self.qb.resume(hash_value)
                self.j.event('added', task.key, hash=hash_value, size=size, deadline=r['deadline'])
                return hash_value
            self.sleep(1)
        raise GuardError('新增停止任务未完成身份确认，保持停止不重发')

    def tick(self):
        """One serialized cycle: local protection first, then independent due feeds."""
        if not RUN_LOCK.acquire(blocking=False):
            return
        try:
            with process_lock(str(self.j.path) + '.lock'):
                self.check_active()
                self.j.reload()
                self.j.data['last_config'] = dict(self.c)
                self.j.save()
                self.reconcile()
                if not self.c['enabled']:
                    return
                for task in self.tasks:
                    self.check_active()
                    if not task.enabled:
                        continue
                    self.check_feed_active(task)
                    generation = self.feed_generations[task.key]
                    state = self.j.data['feeds'].setdefault(task.key, dict(seen=[], last=0))
                    # Adopt a proven v0.1.6 baseline exactly once, without a feed
                    # request or merging newly published items into that baseline.
                    if 'baseline_generation' not in state and generation == 0 and (
                            state['seen'] or any(e['kind'] == 'baseline' and e['site'] == task.key for e in self.j.data['events'])):
                        state['baseline_generation'] = 0
                        self.j.save()
                    baseline = state.get('baseline_generation') != generation
                    attempt_generation = state.get('poll_generation', state.get('baseline_generation'))
                    if attempt_generation == generation and self.now() - state['last'] < task.poll_minutes * 60:
                        continue
                    # Persist attempt time before a potentially failing HTTP call.
                    state.update(last=self.now(), poll_generation=generation)
                    self.j.save()
                    try:
                        candidates = self.source.discover(task)
                        self.check_feed_active(task)
                        if candidates is None:
                            continue
                        if baseline:
                            state['seen'] = list(dict.fromkeys(state['seen'] + [x.tid for x in candidates]))[-20000:]
                            state['baseline_generation'] = generation
                            self.j.event('baseline', task.key, count=len(candidates))
                            continue
                        for candidate in sorted(candidates, key=lambda x: x.published, reverse=True):
                            self.check_feed_active(task)
                            if candidate.tid in state['seen']:
                                continue
                            if not task.min_gb * GB <= candidate.size <= task.max_gb * GB:
                                state['seen'] = (state['seen'] + [candidate.tid])[-20000:]
                                continue
                            if self.seats(task) >= task.max_downloads:
                                break
                            if self.usage() > self.c['budget_gb'] * GB:
                                break
                            if any(r['phase'] in {'pending', 'deleting'} for r in self.records()):
                                break
                            if self.usage() + candidate.size > self.c['budget_gb'] * GB:
                                rows = {r['hash']: r for r in self.snapshot()}
                                if not any(r['phase'] == 'bound' and self.matches(r, rows.get(r['hash']))
                                           and complete(rows[r['hash']]) for r in self.records()):
                                    # Retained legacy tasks can leave room only
                                    # for smaller new candidates in this batch.
                                    continue
                            if self.c['upload_gate_kib'] and self.qb.upload_speed() >= self.c['upload_gate_kib'] * 1024:
                                break
                            try:
                                self.admit(task, candidate)
                            except GuardError as error:
                                self.check_feed_active(task)
                                self.j.event('candidate_hold', task.key, tid=candidate.tid, reason=str(error))
                            self.check_feed_active(task)
                            state['seen'] = (state['seen'] + [candidate.tid])[-20000:]
                            self.j.save()
                    except Exception as error:
                        self.check_active()
                        # Unexpected library exceptions may contain secret URLs.
                        self.j.event('station_error', task.key, error_type=type(error).__name__)
        finally:
            RUN_LOCK.release()
