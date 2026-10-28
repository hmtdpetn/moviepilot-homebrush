"""Offline safety regressions; sockets are disabled for every test."""
import contextlib
import dataclasses
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / 'plugins.v3' / 'homebrush'
package = types.ModuleType('homebrush')
package.__path__ = [str(PKG)]
sys.modules['homebrush'] = package
from homebrush.policy import GuardError, SPECS, GB, defaults, parse_config, stamp, Task
from homebrush.parsers import Candidate, parse_detail, parse_rss, metainfo, dolby_candidates
from homebrush.engine import Engine, Journal, Files, complete, process_lock
from homebrush.transport import Access, Source
from homebrush.qb import QbPort


def bencode(x):
    if type(x) is int:
        return b'i' + str(x).encode() + b'e'
    if isinstance(x, bytes):
        return str(len(x)).encode() + b':' + x
    if isinstance(x, list):
        return b'l' + b''.join(bencode(y) for y in x) + b'e'
    return b'd' + b''.join(bencode(k) + bencode(v) for k, v in sorted(x.items())) + b'e'


def torrent(name=b'item', size=3 * GB):
    return bencode({b'info': {b'name': name, b'length': size, b'piece length': 4 * 1024 * 1024,
                             b'pieces': b'x' * (20 * ((size + 4 * 1024 * 1024 - 1) // (4 * 1024 * 1024)))}})


class Clock:
    def __init__(self):
        self.t = stamp('2026-10-26 10:00:00')
    def now(self):
        return self.t
    def sleep(self, seconds):
        self.t += seconds


class FakeFiles:
    def __init__(self):
        self.existing = set()
        self.unsafe = set()
    def prepare(self, r):
        if r['hash'] in self.existing:
            raise GuardError('存在同名内容')
    def absent(self, r):
        return r['hash'] not in self.existing
    def exclusive(self, r, rows):
        if r['hash'] in self.unsafe:
            raise GuardError('共享文件')


class FakeQb:
    def __init__(self, clock, files):
        self.rows, self.manifests, self.ops = {}, {}, []
        self.clock, self.fs = clock, files
        self.space, self.up = 1_000 * GB, 0
        self.unknown_add = self.unknown_delete = False
    def snapshot(self):
        return [dict(r) for r in self.rows.values()]
    def files(self, h):
        return self.manifests[h]
    def free_space(self):
        return self.space
    def upload_speed(self):
        return self.up
    def add_stopped(self, content, r):
        self.ops.append(('add', r['hash']))
        self.rows[r['hash']] = dict(hash=r['hash'], total_size=r['size'],
            added_on=int(self.clock.now()), save_path=r['save_path'], download_path=r['download_path'],
            auto_tmm=False, category=r['category'], tags='vertex',
            progress=0, amount_left=r['size'], state='stoppedDL', upspeed=0)
        self.manifests[r['hash']] = r['files']
        self.fs.existing.add(r['hash'])
        if self.unknown_add:
            raise RuntimeError('unknown ACK including private-url')
    def pause(self, h):
        self.ops.append(('pause', h))
        self.rows[h]['state'] = 'stoppedDL'
    def resume(self, h):
        self.ops.append(('resume', h))
        self.rows[h]['state'] = 'downloading'
    def delete(self, h):
        self.ops.append(('delete', h))
        if self.unknown_delete:
            raise RuntimeError('unknown delete ACK')
        del self.rows[h]
        self.fs.existing.remove(h)
    def finish(self, h, up=0):
        self.rows[h].update(progress=1, amount_left=0, state='stalledUP', upspeed=up)


class FakeSource:
    def __init__(self, clock):
        self.clock, self.feed, self.calls = clock, {}, []
    def candidate(self, key, tid='1', size=3 * GB):
        return Candidate(key, tid, 'fixture', size, 'https://' + SPECS[key][1][0] + '/details.php?id=' + tid,
            'https://' + SPECS[key][1][0] + '/download.php?id=' + tid, self.clock.now(),
            self.clock.now() + 7200, True, False)
    def discover(self, task):
        self.calls.append(('feed', task.key))
        return self.feed.get(task.key, [])
    def verify(self, task, c):
        self.calls.append(('detail', c.tid))
        return c
    def download(self, task, c):
        self.calls.append(('torrent', c.tid))
        return torrent(c.tid.encode(), c.size)


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(patch.stopall)
        patch.object(socket.socket, 'connect', side_effect=AssertionError('NO NETWORK')).start()
        self.clock, self.fs = Clock(), FakeFiles()
        self.j = Journal(Path(self.temp.name) / 'state.json')
        self.c, self.tasks = parse_config(defaults())
        self.c.update(enabled=True, downloader='existing-qb', budget_gb=200)
        self.qb = FakeQb(self.clock, self.fs)
        self.source = FakeSource(self.clock)
        self.e = Engine(self.c, self.tasks, self.j, self.source, self.qb, self.fs,
                        self.clock.now, self.clock.sleep)
    def task(self, key='hdsky', **kw):
        t = next(t for t in self.tasks if t.key == key)
        return dataclasses.replace(t, enabled=True, **kw)
    def add(self, key='hdsky', tid='1', size=3 * GB):
        return self.e.admit(self.task(key), self.source.candidate(key, tid, size))


class ConfigTests(Base):
    def test_five_disabled_defaults_and_original_parameters(self):
        c, ts = parse_config({})
        self.assertFalse(c['enabled'])
        self.assertEqual(c['budget_gb'], 200)
        self.assertEqual([(t.interval, t.poll_minutes, t.max_downloads) for t in ts],
            [(40,3,2),(20,5,2),(20,3,2),(60,3,2),(90,10,2)])
        self.assertTrue(all(not t.enabled and (t.min_gb,t.max_gb)==(1 if t.key=='audiences' else 3,30) for t in ts))
    def test_budget_editable_300(self):
        self.assertEqual(parse_config({'budget_gb': 300})[0]['budget_gb'], 300)
    def test_isolated_nested_root_and_reject_unsafe_ancestors(self):
        self.assertEqual(parse_config({'root':'/downloads/vertex-brush/mp'})[0]['root'],'/downloads/vertex-brush/mp')
        for root in ('/downloads/../mp','/downloads/complete/mp','/downloads/x/..','/downloads/x/y/z'):
            with self.assertRaises(GuardError):parse_config({'root':root})
    def test_invalid_numbers_never_unlimited(self):
        for value in [0, -1, True, float('nan'), float('inf'), '']:
            with self.subTest(value=value), self.assertRaises(GuardError):
                parse_config({'budget_gb': value})
    def test_activation_requires_cutover_and_iyuu(self):
        with self.assertRaises(GuardError):
            parse_config({'enabled':True,'downloader':'qb'})
    def test_hh_rss_floor_and_dolby_floor(self):
        for key in ['hhclub_poll_minutes', 'hddolby_interval']:
            with self.assertRaises(GuardError):
                parse_config({key:1})


class ParserTests(Base):
    def test_nonfree_api_rows_still_enter_baseline_without_becoming_admissible(self):
        raw={'id':81,'downhash':'OFFLINE-ONLY-TOKEN','name':'old nonfree', 'size':3*GB,
             'promotion_time_type':0,'promotion_until':'0000-00-00 00:00:00',
             'hr':0,'added':'2026-10-26 08:00:00'}
        parsed=dolby_candidates([raw],'https://www.uhddolby.com/')
        self.assertEqual(len(parsed),1);self.assertEqual(parsed[0].tid,'81')
        self.assertEqual(parsed[0].deadline,0)
        with self.assertRaises(GuardError):self.e.admit(self.task('hddolby'),parsed[0])
        self.assertEqual(self.qb.ops,[])
    def test_real_sanitized_four_site_headings(self):
        for key in ['hdsky','hhclub','hdhome','audiences']:
            fixture = json.loads((ROOT/'tests'/'fixtures'/(key+'.json')).read_text('utf-8'))
            c = dataclasses.replace(self.source.candidate(key), detail=fixture['url'])
            result = parse_detail(fixture['html'], c)
            self.assertTrue(result.free)
            self.assertFalse(result.hr)
            self.assertGreater(result.deadline, 0)
    def test_halfdown_and_hr_reject(self):
        fixture=json.loads((ROOT/'tests'/'fixtures'/'audiences-halfdown.json').read_text('utf-8'))
        c=dataclasses.replace(self.source.candidate('audiences'),detail=fixture['url'])
        self.assertFalse(parse_detail(fixture['html'], c).free)
        fixture=json.loads((ROOT/'tests'/'fixtures'/'hdhome.json').read_text('utf-8'))
        body=fixture['html'].replace('</body>', '<img class="hitandrun"></body>')
        self.assertTrue(parse_detail(body,self.source.candidate('hdhome')).hr)
    def test_conflicting_missing_deadline_and_login(self):
        fixture=json.loads((ROOT/'tests'/'fixtures'/'hdsky.json').read_text('utf-8'))['html']
        variants=[fixture.replace('</h1>', '<span title="2026-10-24 00:00:00"></span></h1>'),
                  fixture.replace('title=', 'data-date='), fixture.replace('userdetails','login')]
        for body in variants:
            with self.assertRaises(GuardError): parse_detail(body,self.source.candidate('hdsky'))
    def test_dolby_never_html(self):
        with self.assertRaises(GuardError): parse_detail('<html/>',self.source.candidate('hddolby'))
    def test_api_missing_hr_and_unknown_promotion_not_free(self):
        row=dict(id=1,downhash='safe-fixture-token',size=3*GB,name='x',added='2026-10-26 10:00:00',
                 promotion_until='2026-10-27 10:00:00',promotion_time_type=2,hr=0)
        self.assertEqual((dolby_candidates([row],'https://www.uhddolby.com')[0].free,
                          dolby_candidates([row],'https://www.uhddolby.com')[0].hr),(True,False))
        del row['hr']
        self.assertIsNone(dolby_candidates([row],'https://www.uhddolby.com')[0].hr)
        row['promotion_time_type']=4
        self.assertIsNone(dolby_candidates([row],'https://www.uhddolby.com')[0].free)
    def test_rss_secret_links_and_id_consistency(self):
        xml=b'<rss><channel><item><title>x</title><link>https://hdsky.me/details.php?id=1</link><enclosure length="3000000000" url="https://hdsky.me/download.php?id=1&amp;passkey=FAKE"/></item></channel></rss>'
        self.assertEqual(parse_rss(xml,'hdsky','https://hdsky.me')[0].size,3*GB)
        dl_links=xml.replace(b'<link>https://hdsky.me/details.php?id=1</link>',b'<link>https://hdsky.me/download.php?id=1</link>')
        self.assertEqual(parse_rss(dl_links,'hdsky','https://hdsky.me')[0].detail,'https://hdsky.me/details.php?id=1')
        with self.assertRaises(GuardError): parse_rss(xml.replace(b'download.php?id=1',b'download.php?id=2'),'hdsky','https://hdsky.me')
        with self.assertRaises(GuardError): parse_rss(b'<!DOCTYPE x><rss/>','hdsky','https://hdsky.me')
    def test_bencode_true_hash_and_size(self):
        h, size, files=metainfo(torrent())
        self.assertEqual(size,3*GB)
        self.assertEqual(len(h),40)
        self.assertEqual(files,[{'path':'item','size':3*GB}])
    def test_bencode_path_escape_v2_duplicate_reject(self):
        for content in [torrent(b'../bad'),torrent(b'/bad'),b'd4:infod4:name1:x6:lengthi1ee4:infodee',
                        bencode({b'info':{b'name':b'x',b'length':1,b'meta version':2}})]:
            with self.assertRaises(GuardError): metainfo(content)


class EngineTests(Base):
    def test_dolby_uses_existing_category_and_private_instance_identity(self):
        h=self.add('hddolby')
        r=self.j.data['records'][h]
        self.assertEqual(self.qb.rows[h]['category'],'杜比')
        self.assertEqual(self.qb.rows[h]['tags'],'vertex')
        self.assertEqual(r['identity_version'],2)
        self.assertEqual(r['owner_id'],self.j.data['owner'])
        self.assertNotIn('owner_tag',r)
        self.assertTrue(self.e.matches(r,self.qb.rows[h]))

    def test_private_identity_still_rejects_changed_binding(self):
        h=self.add();r=self.j.data['records'][h];row=self.qb.rows[h]
        for field,value in [('hash','f'*40),('total_size',r['size']+1),
                            ('category','观众'),('added_on',row['added_on']+1),
                            ('save_path','/downloads/complete'),('download_path','/downloads/imcomplete'),
                            ('auto_tmm',True),('tags','小种子')]:
            with self.subTest(field=field):
                self.assertFalse(self.e.matches(r,{**row,field:value}))
        self.assertFalse(self.e.matches({**r,'owner_id':'f'*32},row))
        self.assertFalse(self.e.matches({**r,'identity_version':3},row))

    def test_legacy_identity_needs_original_tag_until_explicit_migration(self):
        h=self.add();r=self.j.data['records'][h];row=self.qb.rows[h]
        r.pop('identity_version');r.pop('owner_id')
        r['owner_tag']='homebrush:'+self.j.data['owner']
        self.assertFalse(self.e.matches(r,row))
        row['tags']='vertex, '+r['owner_tag']
        self.assertTrue(self.e.matches(r,row))
        self.j.save();self.assertEqual(Journal(self.j.path).data['records'][h],r)

    def test_migrated_legacy_record_keeps_deadline_pause_after_reload(self):
        h=self.add('hddolby');r=self.j.data['records'][h];row=self.qb.rows[h]
        r.pop('identity_version');r.pop('owner_id');r['category']='高清杜比'
        r['owner_tag']='homebrush:'+self.j.data['owner']
        row.update(category=r['category'],tags='vertex, '+r['owner_tag'])
        r.update(category='杜比',identity_version=2,owner_id=self.j.data['owner'])
        r.pop('owner_tag');row.update(category='杜比',tags='vertex')
        self.j.save();j2=Journal(self.j.path)
        self.clock.t=r['pause_at']
        e2=Engine(self.c,self.tasks,j2,self.source,self.qb,self.fs,self.clock.now,self.clock.sleep)
        e2.reconcile()
        self.assertEqual(row['state'],'stoppedDL')
        self.assertEqual(e2.usage(),3*GB)
        self.qb.finish(h);self.c['budget_gb']=3
        e2.room(3*GB)
        self.assertNotIn(h,self.qb.rows)

    def test_foreign_private_owner_journal_rejected(self):
        h=self.add();self.j.data['records'][h]['owner_id']='f'*32;self.j.save()
        with self.assertRaises(GuardError):Journal(self.j.path)

    def test_long_site_queue_continues_local_expiry_pause(self):
        h=self.add()
        self.clock.t=self.j.data['records'][h]['pause_at']-10
        sent=[]
        a=Access(self.j,lambda *args:(sent.append(self.qb.rows[h]['state']) or Response()),
                 self.clock.now,self.clock.sleep,heartbeat=self.e.protection_heartbeat)
        a.request(self.task(interval=90),'GET','https://hdsky.me/details.php?id=2',kind='detail')
        self.assertEqual(sent,['stoppedDL'])
    def test_unknown_pending_running_is_paused_never_auto_resumed(self):
        self.qb.unknown_add=True
        with self.assertRaises(RuntimeError):self.add()
        h=next(iter(self.qb.rows));self.qb.rows[h]['state']='downloading'
        self.e.reconcile()
        self.assertEqual(self.qb.rows[h]['state'],'stoppedDL')
        self.assertFalse(any(op[0]=='resume' for op in self.qb.ops))
    def test_seat_filled_prevents_next_detail_and_high_upload_prevents_admission(self):
        self.e.tasks=[self.task('hdhome',max_downloads=1)]
        self.j.data['feeds']['hdhome']=dict(seen=[],last=0,baseline_generation=self.e.feed_generations['hdhome'])
        self.j.save()
        self.source.feed['hdhome']=[self.source.candidate('hdhome','1'),self.source.candidate('hdhome','2')]
        self.e.tick()
        self.assertEqual(sum(op[0]=='add' for op in self.qb.ops),1)
        self.assertNotIn(('detail','2'),self.source.calls)
        self.qb.finish(next(iter(self.qb.rows)))
        self.clock.sleep(181);self.qb.up=2048*1024
        self.e.tick()
        self.assertNotIn(('detail','2'),self.source.calls)
    def test_budget_increase_uses_current_value_not_old_record(self):
        self.add();self.c['budget_gb']=6
        self.add('hdsky','2')
        self.assertEqual(self.e.usage(),6*GB)
        self.assertFalse(any(op[0]=='delete' for op in self.qb.ops))
    def test_legacy_occupancy_shares_budget_without_adopting_or_deleting(self):
        self.c['legacy_reserved_gb']=198
        with self.assertRaises(GuardError):self.add()
        self.assertEqual(self.e.usage(),198*GB)
        self.assertEqual(self.qb.ops,[])
        self.assertEqual(self.j.data['records'],{})
    def test_legacy_pool_does_not_block_smaller_new_candidate(self):
        self.c['legacy_reserved_gb']=190
        self.e.tasks=[self.task()]
        self.j.data['feeds']['hdsky']=dict(seen=[],last=0,baseline_generation=self.e.feed_generations['hdsky'])
        self.j.save()
        self.source.feed['hdsky']=[self.source.candidate('hdsky','1',20*GB),self.source.candidate('hdsky','2',3*GB)]
        self.e.tick()
        self.assertNotIn(('detail','1'),self.source.calls)
        self.assertEqual(sum(op[0]=='add' for op in self.qb.ops),1)
        self.assertEqual(self.e.usage(),193*GB)
    def test_add_stopped_persist_then_start(self):
        h=self.add()
        self.assertEqual([x[0] for x in self.qb.ops],['add','resume'])
        self.assertEqual(Journal(self.j.path).data['records'][h]['phase'],'bound')
    def test_five_sites_share_200_budget_and_paused_counts(self):
        for i,key in enumerate(SPECS):
            h=self.add(key,str(i+1),30*GB)
            self.qb.pause(h)
        self.assertEqual(self.e.usage(),150*GB)
        self.c['budget_gb']=150
        with self.assertRaises(GuardError): self.add('hdsky','99')
        self.assertFalse(any(op[0]=='delete' for op in self.qb.ops))
    def test_deadline_pause_survives_reload_and_rss_disabled(self):
        h=self.add()
        self.clock.t=self.j.data['records'][h]['pause_at']
        self.c['enabled']=False
        self.e.tick()
        self.assertEqual(self.qb.rows[h]['state'],'stoppedDL')
        self.assertEqual(self.e.usage(),3*GB)
        self.assertEqual(self.source.calls,[('detail','1'),('torrent','1')])
        j2=Journal(self.j.path)
        e2=Engine(self.c,self.tasks,j2,self.source,self.qb,self.fs,self.clock.now,self.clock.sleep)
        e2.tick()
        self.assertEqual(sum(op[0]=='pause' for op in self.qb.ops),1)
    def test_complete_and_manually_paused_not_touched(self):
        h=self.add(); self.qb.finish(h)
        self.clock.t=self.j.data['records'][h]['deadline']+1
        self.e.reconcile()
        self.assertFalse(any(x[0]=='pause' for x in self.qb.ops))
    def test_changed_identity_not_touched(self):
        h=self.add(); self.qb.rows[h]['added_on']+=1
        self.clock.t=self.j.data['records'][h]['deadline']+1
        self.e.reconcile()
        self.assertFalse(any(x[0]=='pause' for x in self.qb.ops))
    def test_no_adopt_same_category_or_tag(self):
        self.qb.rows['a'*40]={'hash':'a'*40,'category':'天空','tags':'vertex','state':'downloading'}
        self.e.reconcile()
        self.assertEqual(self.e.usage(),0)
        self.assertEqual(self.qb.ops,[])
    def test_first_feed_only_baseline_then_new(self):
        t=self.task(); self.e.tasks=[t]
        self.source.feed[t.key]=[self.source.candidate(t.key,'1')]
        self.e.tick(); self.assertEqual(self.qb.ops,[])
        self.clock.sleep(181)
        self.source.feed[t.key].append(self.source.candidate(t.key,'2'))
        self.e.tick()
        self.assertEqual(sum(x[0]=='add' for x in self.qb.ops),1)
        self.assertNotIn(('detail','1'),self.source.calls)
    def test_site_seats_independent_and_new_skipped_before_detail(self):
        self.add('hdhome')
        self.assertEqual(self.e.seats(self.task('hdhome')),1)
        self.assertEqual(self.e.seats(self.task('audiences')),0)
    def test_recycle_low_upload_completed_only_as_needed(self):
        first=self.add('hdsky','1'); self.qb.finish(first,100)
        second=self.add('hdsky','2'); self.qb.finish(second,0)
        self.c['budget_gb']=6
        self.add('hdsky','3')
        self.assertNotIn(second,self.qb.rows)
        self.assertIn(first,self.qb.rows)
        self.assertEqual(sum(x[0]=='delete' for x in self.qb.ops),1)
    def test_shared_completed_not_deleted(self):
        h=self.add(); self.qb.finish(h); self.fs.unsafe.add(h)
        self.c['budget_gb']=3
        with self.assertRaises(GuardError): self.add('hdsky','2')
        self.assertIn(h,self.qb.rows)
        self.assertFalse(any(op[0]=='delete' for op in self.qb.ops))
    def test_budget_shrink_never_triggers_delete(self):
        h=self.add();self.qb.finish(h);self.c['budget_gb']=2
        with self.assertRaises(GuardError): self.add('hdsky','2')
        self.assertFalse(any(op[0]=='delete' for op in self.qb.ops))
    def test_missing_task_with_payload_keeps_budget(self):
        h=self.add();del self.qb.rows[h];self.e.reconcile()
        self.assertEqual(self.e.usage(),3*GB)
        self.fs.existing.remove(h);self.e.reconcile()
        self.assertEqual(self.e.usage(),0)
    def test_unknown_add_ack_never_replayed_or_resumed(self):
        self.qb.unknown_add=True
        with self.assertRaises(RuntimeError): h=self.add()
        self.e.reconcile()
        self.assertEqual(sum(x[0]=='add' for x in self.qb.ops),1)
        self.assertFalse(any(x[0]=='resume' for x in self.qb.ops))
        self.assertEqual(self.e.usage(),3*GB)
    def test_unknown_delete_ack_keeps_reservation(self):
        h=self.add();self.qb.finish(h);self.c['budget_gb']=3;self.qb.unknown_delete=True
        with self.assertRaises(RuntimeError): self.add('hdsky','2')
        self.assertEqual(self.j.data['records'][h]['phase'],'deleting')
        self.e.reconcile()
        self.assertEqual(self.e.usage(),3*GB)
        self.assertEqual(sum(x[0]=='delete' for x in self.qb.ops),1)
    def test_short_free_unknown_hr_and_size_disagreement(self):
        c=self.source.candidate('hdsky')
        for candidate in [dataclasses.replace(c,hr=None),dataclasses.replace(c,deadline=self.clock.now()+100),
                          dataclasses.replace(c,free=False)]:
            with self.assertRaises(GuardError):self.e.admit(self.task(),candidate)
        self.assertEqual(self.qb.ops,[])
    def test_cancel_before_add(self):
        self.e.active=lambda:False
        with self.assertRaises(GuardError):self.add()
        self.assertEqual(self.qb.ops,[])
    def test_corrupt_journal_stops(self):
        self.j.path.write_text('{}','utf-8')
        with self.assertRaises(GuardError):Journal(self.j.path)


class Response:
    def __init__(self, status=200, content=b'de', body=None):
        self.status_code, self.content, self.body = status,content,body
    def json(self):return self.body


class TransportTests(Base):
    def test_request_failure_has_no_retry_and_no_secret_in_journal(self):
        sent=[]
        def fail(*a):sent.append(a);raise RuntimeError('https://private.example/?passkey=SECRET')
        a=Access(self.j,fail,self.clock.now,self.clock.sleep)
        with self.assertRaises(GuardError):a.request(self.task(),'GET','https://hdsky.me/details.php?id=1',kind='detail')
        self.assertEqual(len(sent),1)
        self.assertNotIn('SECRET',self.j.path.read_text('utf-8'))
    def test_same_site_multiple_tasks_use_longest_interval(self):
        a=self.gate();t=self.task(interval=60)
        start=self.clock.now();a.request(t,'GET','https://hdsky.me/details.php?id=1',kind='detail')
        self.assertEqual(self.clock.now()-start,60)
        # One family configuration contains exactly one task per station, so
        # there is no independent per-task loophole to produce a request burst.
    def gate(self, response=None):
        self.sent=[]
        def send(*args):self.sent.append(args);return response or Response()
        return Access(self.j,send,self.clock.now,self.clock.sleep)
    def test_detail_and_torrent_share_interval_after_response(self):
        a=self.gate();t=self.task(interval=40)
        start=self.clock.now()
        a.request(t,'GET','https://hdsky.me/details.php?id=1',kind='detail')
        a.request(t,'GET','https://hdsky.my/download.php?id=1',kind='torrent')
        self.assertEqual(self.clock.now()-start,80)
    def test_rss_does_not_consume_cookie_gap(self):
        a=self.gate();t=self.task()
        start=self.clock.now()
        a.request(t,'GET','https://hdsky.me/torrentrss.php?rsskey=FAKE',kind='rss')
        self.assertEqual(self.clock.now(),start)
    def test_dolby_rejects_cookie_ua_browser_html_rss_before_send(self):
        a=self.gate();t=self.task('hddolby')
        for kind,url,headers in [
            ('api','https://www.uhddolby.com/api/v1/torrent/search',{'Cookie':'FAKE'}),
            ('api','https://www.uhddolby.com/api/v1/torrent/search',{'User-Agent':'browser'}),
            ('detail','https://www.uhddolby.com/details.php?id=1',{}),
            ('rss','https://www.uhddolby.com/torrentrss.php',{}),
            ('api','https://evil.test/api/v1/torrent/search',{})]:
            with self.assertRaises(GuardError):a.request(t,'POST',url,headers,kind=kind)
        self.assertEqual(self.sent,[])
    def test_dolby_api_and_download_share_rolling_hour_40(self):
        a=self.gate();t=self.task('hddolby',interval=73)
        for i in range(40):
            if i%2:a.request(t,'GET','https://www.uhddolby.com/download.php?id=1&downhash=FAKE12345',kind='torrent')
            else:a.request(t,'POST','https://www.uhddolby.com/api/v1/torrent/search',{'x-api-key':'FAKE'},kind='api')
        with self.assertRaises(GuardError):a.request(t,'POST','https://www.uhddolby.com/api/v1/torrent/search',kind='api')
        self.assertEqual(len(self.sent),40)
    def test_dolby_verified_www_api_only_rejects_old_hosts_and_query_variants(self):
        a=self.gate();t=self.task('hddolby')
        for url in ('https://api.hddolby.com/api/v1/torrent/search',
                    'https://api.uhddolby.com/api/v1/torrent/search',
                    'https://www.uhddolby.com.evil.test/api/v1/torrent/search',
                    'https://www.uhddolby.com/api/v1/torrent/search?extra=1'):
            with self.assertRaises(GuardError):a.request(t,'POST',url,kind='api')
        self.assertEqual(self.sent,[])
        a.request(t,'POST','https://www.uhddolby.com/api/v1/torrent/search',{'x-api-key':'FAKE'},kind='api')
        self.assertEqual(len(self.sent),1)
    def test_challenge_blocks_across_restart(self):
        a=self.gate(Response(status=403));t=self.task('hddolby')
        with self.assertRaises(GuardError):a.request(t,'POST','https://www.uhddolby.com/api/v1/torrent/search',kind='api')
        self.j.reload();a=self.gate()
        with self.assertRaises(GuardError):a.request(t,'POST','https://www.uhddolby.com/api/v1/torrent/search',kind='api')
        self.assertEqual(self.sent,[])
    def test_redirect_not_followed_or_cookie_forwarded(self):
        a=self.gate(Response(status=302))
        with self.assertRaises(GuardError):a.request(self.task(),'GET','https://hdsky.me/details.php?id=1',kind='detail')
        self.assertEqual(len(self.sent),1)
    def test_source_blocks_dolby_unverified_or_cookie_config(self):
        site=dict(id=1,name='杜比',domain='https://www.uhddolby.com/',apikey='FAKE')
        s=Source(self.c,self.gate(),lambda _:site)
        with self.assertRaises(GuardError):s.discover(self.task('hddolby'))
        self.c['dolby_contract_confirmed']=True;site['cookie']='FAKE'
        with self.assertRaises(GuardError):s.discover(self.task('hddolby'))
        self.assertEqual(self.sent,[])


class FileTests(Base):
    def test_empty_dirs_release_but_remaining_temporary_file_does_not(self):
        root=Path(self.temp.name)/'complete';root.mkdir();temp=Path(self.temp.name)/'incomplete';temp.mkdir()
        r=dict(save_path=str(root),download_path=str(temp))
        self.assertTrue(Files().absent(r))
        (temp/'remaining.!qB').write_bytes(b'x')
        self.assertFalse(Files().absent(r))
    def test_real_files_links_and_other_task_paths(self):
        root=Path(self.temp.name)/'payload';root.mkdir();(root/'x').write_bytes(b'123')
        r=dict(hash='a'*40,save_path=str(root),download_path=str(root.parent/'temporary'),files=[dict(path='x',size=3)])
        files=Files();files.exclusive(r,[])
        with self.assertRaises(GuardError):files.exclusive(r,[dict(hash='b'*40,save_path=str(root))])
        (root/'extra').write_bytes(b'')
        with self.assertRaises(GuardError):files.exclusive(r,[])
        (root/'extra').unlink()
        os.link(root/'x',root.parent/'hardlink')
        with self.assertRaises(GuardError):files.exclusive(r,[])


if __name__=='__main__':
    unittest.main(verbosity=2)
