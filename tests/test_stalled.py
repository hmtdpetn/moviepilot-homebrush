"""No-speed deletion policy: continuous observation, exact binding and partial-file safety."""
from copy import deepcopy
import os
from pathlib import Path
from unittest.mock import patch

from test_family import Base, GuardError, Journal, Engine, Files, GB
import test_mp_contracts as contracts
from homebrush.policy import defaults, parse_config


class StalledTests(Base):
    stub_app = contracts.ContractTests.stub_app
    load_plugin = contracts.ContractTests.load_plugin

    def setUp(self):
        super().setUp()
        self.fs.exclusive_stalled = self.fs.exclusive
        self.zero_count = 0

    def zero(self):
        self.zero_count += 1
        h = self.add(tid=str(self.zero_count))
        self.qb.rows[h].update(downloaded=0, dlspeed=0, state='stalledDL')
        return h

    def observe(self, seconds):
        self.e.reconcile()
        while seconds > 0:
            step = min(30, seconds)
            self.clock.sleep(step)
            self.e.reconcile()
            seconds -= step

    def test_default_editable_form_zero_disable_and_validation(self):
        self.assertEqual(defaults()['stalled_minutes'], 20)
        self.assertEqual(parse_config({'stalled_minutes':'7'})[0]['stalled_minutes'], 7)
        self.assertEqual(parse_config({'stalled_minutes':0})[0]['stalled_minutes'], 0)
        for value in (-1, 1.5, True, float('nan'), 10081):
            with self.assertRaises(GuardError):parse_config({'stalled_minutes':value})
        p = self.load_plugin();p.init_plugin({**defaults(), 'stalled_minutes':'13'})
        forms, _ = p.get_form()
        def fields(node):
            if isinstance(node, list):
                for child in node:yield from fields(child)
            if isinstance(node, dict):
                if node.get('props',{}).get('model') == 'stalled_minutes':yield node
                yield from fields(node.get('content',[]))
        control = list(fields(forms))
        self.assertEqual(len(control), 1)
        self.assertEqual(control[0]['props']['type'], 'number')
        self.assertEqual(p._config['stalled_minutes'], 13)

    def test_twenty_minutes_deletes_only_exact_task_and_files(self):
        h = self.zero()
        neighbor = self.add('hdhome','2')
        self.observe(1199)
        self.assertIn(h, self.qb.rows)
        self.clock.sleep(1);self.e.reconcile()
        self.assertNotIn(h, self.qb.rows)
        self.assertNotIn(h, self.fs.existing)
        self.assertIn(neighbor, self.qb.rows)
        self.assertEqual(self.j.data['records'][h]['phase'], 'removed')
        self.assertEqual([op for op in self.qb.ops if op[0] in {'pause','delete'}], [('pause',h),('delete',h)])
        self.assertEqual(self.e.usage(), 3*GB)

    def test_adjustable_one_minute_and_zero_disables(self):
        h = self.zero();self.c['stalled_minutes']=1
        self.observe(60);self.assertNotIn(h,self.qb.rows)
        h = self.zero();self.c['stalled_minutes']=0
        self.observe(1800);self.assertIn(h,self.qb.rows)
        self.assertNotIn('stall_watch',self.j.data['records'][h])

    def test_positive_speed_even_one_byte_or_zero_speed_new_bytes_resets(self):
        for changed in ({'dlspeed':1}, {'downloaded':1}, {'amount_left':3*GB-1}):
            with self.subTest(changed=changed):
                h = self.zero();self.observe(1170)
                self.qb.rows[h].update(changed)
                self.clock.sleep(30);self.e.reconcile()
                self.assertIn(h,self.qb.rows)
                self.qb.pause(h)  # Keep each subcase independent.

    def test_pause_queue_checking_complete_and_unknown_counters_never_delete(self):
        for state in ('stoppedDL','pausedDL','checkingDL','checkingUP','queuedDL','moving','error','missingFiles'):
            with self.subTest(state=state):
                h=self.zero();self.qb.rows[h]['state']=state
                self.observe(1230)
                self.assertIn(h,self.qb.rows)
                self.assertNotIn('stall_watch',self.j.data['records'][h])
                self.qb.pause(h)
        h=self.zero();self.qb.finish(h);self.observe(1230);self.assertIn(h,self.qb.rows)
        h=self.zero();self.qb.rows[h].pop('downloaded');self.observe(1230);self.assertIn(h,self.qb.rows)

    def test_sampling_gap_does_not_count_offline_time(self):
        h=self.zero();self.observe(1140)
        self.clock.sleep(300);self.e.reconcile()
        self.assertIn(h,self.qb.rows)
        self.assertEqual(self.j.data['records'][h]['stall_watch']['since'],self.clock.now())

    def test_short_reload_retains_observed_timer_and_long_reload_restarts(self):
        h=self.zero();self.observe(1170)
        self.j=Journal(self.j.path)
        self.e=Engine(self.c,self.tasks,self.j,self.source,self.qb,self.fs,self.clock.now,self.clock.sleep)
        self.clock.sleep(30);self.e.reconcile()
        self.assertNotIn(h,self.qb.rows)

    def test_deadline_paused_and_manual_paused_tasks_keep_files(self):
        h=self.zero();self.observe(1170)
        self.clock.t=self.j.data['records'][h]['pause_at']
        self.e.reconcile()
        self.assertEqual(self.qb.rows[h]['state'],'stoppedDL')
        self.observe(1200)
        self.assertIn(h,self.fs.existing)
        self.assertFalse(any(op[0]=='delete' for op in self.qb.ops))

    def test_shared_file_guard_holds_without_deleting_or_stopping(self):
        h=self.zero();self.fs.unsafe.add(h)
        self.observe(1200)
        self.assertIn(h,self.qb.rows)
        self.assertTrue(self.j.data['records'][h]['stall_cleanup_hold'])
        self.assertFalse(any(op[0] in {'pause','delete'} for op in self.qb.ops))

    def test_changed_identity_clears_timer_and_never_deletes(self):
        h=self.zero();self.observe(1170)
        self.qb.rows[h]['added_on']+=1
        self.clock.sleep(30);self.e.reconcile()
        self.assertIn(h,self.qb.rows)
        self.assertNotIn('stall_watch',self.j.data['records'][h])

    def test_progress_during_stop_is_retained_and_not_automatically_resumed(self):
        h=self.zero();self.observe(1170)
        pause=self.qb.pause
        def advancing(key):
            pause(key);self.qb.rows[key]['downloaded']+=1
        with patch.object(self.qb,'pause',advancing):
            self.clock.sleep(30);self.e.reconcile()
        self.assertIn(h,self.qb.rows)
        self.assertEqual(self.qb.rows[h]['state'],'stoppedDL')
        self.assertTrue(self.j.data['records'][h]['stall_cleanup_hold'])
        self.assertFalse(any(op[0]=='delete' for op in self.qb.ops))

    def test_unknown_delete_ack_is_not_replayed_and_reservation_stays(self):
        h=self.zero();self.qb.unknown_delete=True
        self.observe(1260)
        self.assertEqual(sum(op[0]=='delete' for op in self.qb.ops),1)
        self.assertEqual(self.j.data['records'][h]['phase'],'deleting')
        self.assertEqual(self.e.usage(),3*GB)
        del self.qb.rows[h];self.fs.existing.remove(h)
        self.clock.sleep(30);self.e.reconcile()
        self.assertEqual(self.e.usage(),0)
        self.assertTrue(any(x['kind']=='stalled_deleted' for x in self.j.data['events']))

    def test_corrupt_timer_is_rejected(self):
        h=self.zero();self.e.reconcile()
        self.j.data['records'][h]['stall_watch']['since']='bad'
        self.j.save()
        with self.assertRaises(GuardError):Journal(self.j.path)

    def test_cancel_before_stop_keeps_payload_and_never_deletes(self):
        h=self.zero();self.observe(1170);self.e.active=lambda:False
        self.clock.sleep(30);self.e.reconcile()
        self.assertIn(h,self.fs.existing)
        self.assertFalse(any(op[0] in {'pause','delete'} for op in self.qb.ops))


class PartialFilesTests(Base):
    def sample(self):
        root=Path(self.temp.name)/'payload'
        complete=root/'complete'/'a';partial=root/'incomplete'/'a'
        partial.mkdir(parents=True)
        row=dict(hash='a'*40,save_path=str(complete),download_path=str(partial),files=[dict(path='movie/file.mkv',size=100)])
        (partial/'movie').mkdir()
        file=partial/'movie/file.mkv.!qB';file.write_bytes(b'x'*20)
        return row,file

    def test_partial_and_preallocated_known_files_are_valid_and_not_modified(self):
        row,file=self.sample();Files().exclusive_stalled(row,[])
        file.write_bytes(b'x'*100);Files().exclusive_stalled(row,[])
        self.assertEqual(file.read_bytes(),b'x'*100)

    def test_extra_file_oversize_duplicate_alias_and_sharing_are_rejected(self):
        row,file=self.sample();guard=Files()
        extra=file.parent/'unrelated.txt';extra.write_bytes(b'keep')
        with self.assertRaises(GuardError):guard.exclusive_stalled(row,[])
        extra.unlink();file.write_bytes(b'x'*101)
        with self.assertRaises(GuardError):guard.exclusive_stalled(row,[])
        file.write_bytes(b'x')
        alias=file.with_name('file.mkv');alias.write_bytes(b'x')
        with self.assertRaises(GuardError):guard.exclusive_stalled(row,[])
        alias.unlink()
        with self.assertRaises(GuardError):guard.exclusive_stalled(row,[dict(hash='b'*40,save_path=row['download_path'])])
        self.assertTrue(file.exists())

    def test_hard_link_shared_payload_is_rejected(self):
        row,file=self.sample();other=Path(self.temp.name)/'other.mkv'
        os.link(file,other)
        with self.assertRaises(GuardError):Files().exclusive_stalled(row,[])
        self.assertTrue(other.exists())

    def test_empty_never_started_roots_are_allowed(self):
        row,file=self.sample();file.unlink()
        Files().exclusive_stalled(row,[])

    def test_unreadable_directory_is_not_mistaken_for_empty(self):
        row,file=self.sample()
        with patch('os.scandir',side_effect=PermissionError('test')):
            with self.assertRaises(GuardError):Files().exclusive_stalled(row,[])
