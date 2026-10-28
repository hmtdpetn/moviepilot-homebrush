"""RSS cursor continuity across parameter saves, activation changes and in-flight cancellation."""
from copy import deepcopy
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch

from test_family import Base, Engine, Journal, GuardError
import test_mp_contracts as contracts
from homebrush.engine import RUN_LOCK
from homebrush.policy import parse_config, defaults


class FeedContinuityTests(Base):
    stub_app = contracts.ContractTests.stub_app
    load_plugin = contracts.ContractTests.load_plugin

    def rebuild(self, changes=None):
        raw={**self.c,'cutover_confirmed':True,'iyuu_exclusion_confirmed':True,**(changes or {})}
        self.c,self.tasks=parse_config(raw)
        self.j=Journal(self.j.path)
        self.e=Engine(self.c,self.tasks,self.j,self.source,self.qb,self.fs,self.clock.now,self.clock.sleep)
        return self.e

    def start(self, *keys):
        changes={key+'_enabled':True for key in keys}
        for key in keys:self.source.feed[key]=[self.source.candidate(key,'1' if key=='hdhome' else '10')]
        self.rebuild(changes);self.e.tick()

    def baseline_events(self, key='hdhome'):
        return [x for x in self.j.data['events'] if x['kind']=='baseline' and x['site']==key]

    def test_limits_changes_preserve_cursor_poll_time_and_new_item(self):
        self.start('hdhome')
        state=deepcopy(self.j.data['feeds']['hdhome'])
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        self.clock.sleep(30)
        self.rebuild({'hdhome_max_downloads':1,'budget_gb':300,'stalled_minutes':7,
                      'hdhome_interval':25,'hdhome_before_minutes':25})
        self.e.tick()
        self.assertEqual(self.j.data['feeds']['hdhome'],state)
        self.assertEqual(sum(x[0]=='feed' for x in self.source.calls),1)
        self.clock.sleep(150);self.e.tick()
        self.assertEqual(sum(x[0]=='add' for x in self.qb.ops),1)
        self.assertEqual(len(self.baseline_events()),1)
        self.assertIn('2',self.j.data['feeds']['hdhome']['seen'])

    def test_enable_another_site_only_baselines_that_site(self):
        self.start('hdhome')
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        self.source.feed['hdsky']=[self.source.candidate('hdsky','10')]
        self.clock.sleep(180);self.rebuild({'hdsky_enabled':True});self.e.tick()
        self.assertEqual(len(self.baseline_events('hdhome')),1)
        self.assertEqual(len(self.baseline_events('hdsky')),1)
        self.assertIn(('detail','2'),self.source.calls)
        self.assertNotIn(('detail','10'),self.source.calls)

    def test_off_then_on_without_any_disabled_tick_creates_new_baseline(self):
        self.start('hdhome')
        self.rebuild({'hdhome_enabled':False})
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        self.rebuild({'hdhome_enabled':True});self.e.tick()
        self.assertEqual(self.qb.ops,[])
        self.assertEqual(len(self.baseline_events()),2)
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','3'))
        self.clock.sleep(180);self.e.tick()
        self.assertIn(('detail','3'),self.source.calls)
        self.assertNotIn(('detail','2'),self.source.calls)

    def test_global_off_on_without_tick_is_also_an_activation_change(self):
        self.start('hdhome')
        self.rebuild({'enabled':False})
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        self.rebuild({'enabled':True});self.e.tick()
        self.assertEqual(self.qb.ops,[])
        self.assertEqual(len(self.baseline_events()),2)

    def test_site_record_changed_only_resets_its_feed(self):
        self.start('hdhome','hdsky')
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        self.source.feed['hdsky'].append(self.source.candidate('hdsky','11'))
        self.clock.sleep(180);self.rebuild({'hdhome_site_id':7});self.e.tick()
        self.assertEqual(len(self.baseline_events('hdhome')),2)
        self.assertEqual(len(self.baseline_events('hdsky')),1)
        self.assertNotIn(('detail','2'),self.source.calls)
        self.assertIn(('detail','11'),self.source.calls)

    def test_legacy_seen_baseline_adopted_without_immediate_fetch_or_rebase(self):
        self.c['hdhome_enabled']=True
        self.j.data['last_config']=dict(self.c)
        self.j.data['feeds']['hdhome']=dict(seen=['1'],last=self.clock.now())
        self.j.event('baseline','hdhome',count=1)
        self.e.feed_control.path.unlink()  # Simulate v0.1.6, which had no control file.
        self.source.feed['hdhome']=[self.source.candidate('hdhome','1'),self.source.candidate('hdhome','2')]
        self.rebuild();self.e.tick()
        self.assertEqual(self.source.calls,[])
        self.assertEqual(self.j.data['feeds']['hdhome']['seen'],['1'])
        self.clock.sleep(180);self.e.tick()
        self.assertIn(('detail','2'),self.source.calls)
        self.assertEqual(len(self.baseline_events()),1)

    def test_empty_legacy_baseline_event_is_also_preserved(self):
        self.c['hdhome_enabled']=True
        self.j.data['last_config']=dict(self.c)
        self.j.data['feeds']['hdhome']=dict(seen=[],last=self.clock.now())
        self.j.event('baseline','hdhome',count=0)
        self.e.feed_control.path.unlink()
        self.source.feed['hdhome']=[self.source.candidate('hdhome','2')]
        self.rebuild();self.clock.sleep(180);self.e.tick()
        self.assertIn(('detail','2'),self.source.calls)
        self.assertEqual(len(self.baseline_events()),1)

    def test_cancelled_inflight_response_does_not_consume_unseen_ids(self):
        self.start('hdhome');self.clock.sleep(180)
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        active=[True];self.e.active=lambda:active[0]
        discover=self.source.discover
        def returning(task):
            result=discover(task);active[0]=False;return result
        with patch.object(self.source,'discover',returning):
            with self.assertRaises(GuardError):self.e.tick()
        self.assertNotIn('2',self.j.data['feeds']['hdhome']['seen'])
        self.rebuild();self.clock.sleep(180);self.e.tick()
        self.assertIn(('detail','2'),self.source.calls)
        self.assertEqual(len(self.baseline_events()),1)

    def test_cancelled_admission_does_not_mark_candidate_seen(self):
        self.start('hdhome');self.clock.sleep(180)
        self.source.feed['hdhome'].append(self.source.candidate('hdhome','2'))
        active=[True];self.e.active=lambda:active[0]
        def cancelled(*args):
            active[0]=False;raise GuardError('配置已停用或替换')
        with patch.object(self.e,'admit',cancelled):
            with self.assertRaises(GuardError):self.e.tick()
        self.assertNotIn('2',self.j.data['feeds']['hdhome']['seen'])
        self.rebuild();self.clock.sleep(180);self.e.tick()
        self.assertIn(('detail','2'),self.source.calls)

    def test_initial_failed_baseline_respects_poll_period_after_reload(self):
        self.source.feed['hdhome']=[self.source.candidate('hdhome','1')]
        self.rebuild({'hdhome_enabled':True})
        with patch.object(self.source,'discover',side_effect=RuntimeError('network')) as request:
            self.e.tick();self.clock.sleep(30);self.rebuild();self.e.tick()
            self.assertEqual(request.call_count,1)
        self.clock.sleep(150);self.e.tick()
        self.assertEqual(len(self.baseline_events()),1)
        self.assertEqual(self.qb.ops,[])

    def test_corrupt_feed_control_blocks_feeds_but_keeps_deadline_protection(self):
        self.start('hdhome');h=self.add('hdhome','2')
        self.e.feed_control.path.write_text('{}','utf-8')
        self.clock.t=self.j.data['records'][h]['pause_at']
        calls=list(self.source.calls)
        with self.assertRaises(GuardError):self.e.tick()
        self.assertEqual(self.qb.rows[h]['state'],'stoppedDL')
        self.assertEqual(self.source.calls,calls)

    def test_plugin_records_quick_toggles_without_any_scheduler_tick(self):
        p=self.load_plugin()
        config={**defaults(),'enabled':True,'downloader':'existing-qb','cutover_confirmed':True,
                'iyuu_exclusion_confirmed':True,'hdhome_enabled':True}
        p.init_plugin(config);first=p._feed_generations['hdhome']
        p.init_plugin({**config,'hdhome_enabled':False})
        p.init_plugin(config)
        self.assertGreater(p._feed_generations['hdhome'],first)
        generation=p._feed_generations['hdhome']
        p.init_plugin({**config,'hdhome_max_downloads':1})
        self.assertEqual(p._feed_generations['hdhome'],generation)

    def test_invalid_draft_does_not_count_as_intentional_disable(self):
        p=self.load_plugin()
        config={**defaults(),'enabled':True,'downloader':'existing-qb','cutover_confirmed':True,
                'iyuu_exclusion_confirmed':True,'hdhome_enabled':True}
        p.init_plugin(config);generation=p._feed_generations['hdhome']
        p._journal.data['last_config']=dict(config);p._journal.save()
        p.init_plugin({**config,'budget_gb':-1});self.assertTrue(p._config_error)
        p.init_plugin({**config,'hdhome_max_downloads':1})
        self.assertEqual(p._feed_generations['hdhome'],generation)

    def test_new_disabled_install_keeps_owner_across_configuration_saves(self):
        p=self.load_plugin();p.init_plugin(defaults());owner=p._journal.data['owner']
        p.init_plugin({**defaults(),'budget_gb':300})
        self.assertEqual(p._journal.data['owner'],owner)
        self.assertFalse(p._feed_error)

    def test_configuration_does_not_wait_for_long_running_feed_lock(self):
        p=self.load_plugin();p.init_plugin(defaults())
        held=Event();release=Event()
        def worker():
            with RUN_LOCK:
                held.set();release.wait(3)
        thread=Thread(target=worker);thread.start();self.assertTrue(held.wait(1))
        try:
            p.init_plugin({**defaults(),'hdhome_enabled':True})
            self.assertTrue(thread.is_alive())
        finally:
            release.set();thread.join(2)

    def test_old_cancelled_tick_cannot_set_new_configuration_warning(self):
        p=self.load_plugin();p.init_plugin(defaults())
        def old_tick():
            p.init_plugin({**defaults(),'budget_gb':300})
            raise GuardError('配置已停用或替换')
        p._engine=SimpleNamespace(tick=old_tick)
        p.tick()
        self.assertEqual(p._last_error,'')
        self.assertEqual(p._config['budget_gb'],300)
        self.assertIsNone(p._engine)

    def test_cancelled_constructor_cannot_publish_old_engine_after_config_save(self):
        p=self.load_plugin();config={**defaults(),'downloader':'existing-qb'}
        p.init_plugin(config)
        def connection(*args,**kwargs):
            p.init_plugin({**config,'budget_gb':300})
            return SimpleNamespace(type='qbittorrent',instance=SimpleNamespace(qbc=object()))
        import sys
        with patch.object(sys.modules['app.sdk.services'].DownloaderHelper,'get_service',connection,create=True):
            p.tick()
        self.assertIsNone(p._engine)
        self.assertEqual(p._config['budget_gb'],300)
        self.assertEqual(p._last_error,'')
