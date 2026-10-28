"""Transfer accounting boundaries: restart, recycling, gaps, midnight and no mutations."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from test_family import Base, stamp
import test_mp_contracts as contracts
from homebrush.traffic import Traffic, chart, page
from homebrush.qb import QbPort


class TrafficTests(Base):
    def setUp(self):
        super().setUp()
        self.stats = Traffic(Path(self.temp.name) / 'traffic.sqlite3')
        self.owner = 'a' * 32
        self.now = stamp('2026-10-29 10:00:00')

    def observation(self, key='hdhome', down=1000, up=500, dlspeed=100, upspeed=20, added=None):
        record = dict(hash='b' * 40, site=key, added_on=int(self.now - 100 if added is None else added), title='fixture')
        row = dict(name='<fixture>', downloaded=down, uploaded=up, dlspeed=dlspeed, upspeed=upspeed,
                   progress=.5, state='downloading')
        return record, row

    def test_initial_lifetime_is_not_misattributed_to_today_and_restart_does_not_double(self):
        row = self.observation()
        self.stats.record(self.owner, [row], self.now)
        self.stats = Traffic(self.stats.path)
        self.stats.record(self.owner, [row], self.now + 30)
        site = next(x for x in self.stats.read(self.now + 30)['sites'] if x['key'] == 'hdhome')
        self.assertEqual((site['total_download'], site['total_upload']), (1000, 500))
        self.assertEqual((site['today_download'], site['today_upload']), (0, 0))

    def test_new_task_first_observation_and_delta_and_counter_reset(self):
        record, row = self.observation(added=self.now)
        self.stats.record(self.owner, [(record, row)], self.now)
        row.update(downloaded=1200, uploaded=700)
        self.stats.record(self.owner, [(record, row)], self.now + 30)
        row.update(downloaded=30, uploaded=40)
        self.stats.record(self.owner, [(record, row)], self.now + 60)
        site = next(x for x in self.stats.read(self.now + 60)['sites'] if x['key'] == 'hdhome')
        self.assertEqual((site['total_download'], site['total_upload']), (1230, 740))
        self.assertEqual((site['today_download'], site['today_upload']), (1230, 740))

    def test_removed_task_has_zero_current_speed_and_keeps_counters(self):
        self.stats.record(self.owner, [self.observation()], self.now)
        self.stats.record(self.owner, [], self.now + 30)
        data = self.stats.read(self.now + 30)
        site = next(x for x in data['sites'] if x['key'] == 'hdhome')
        self.assertEqual((site['tasks'], site['download_speed'], site['upload_speed']), (0, 0, 0))
        self.assertEqual(site['total_download'], 1000)
        self.assertEqual(data['tasks'][0]['known_ul'], 500)
        self.assertIn('历史记录（当前未匹配）', json.dumps(page(data), ensure_ascii=False))

    def test_speeds_sum_only_once_per_owned_identity(self):
        a = self.observation()
        b = self.observation(dlspeed=300, upspeed=90)
        b[0]['hash'] = 'c' * 40
        self.stats.record(self.owner, [a, a, b], self.now)
        site = next(x for x in self.stats.read(self.now)['sites'] if x['key'] == 'hdhome')
        self.assertEqual((site['tasks'], site['download_speed'], site['upload_speed']), (2, 400, 110))

    def test_midnight_uses_beijing_and_does_not_carry_yesterday_into_today(self):
        start = stamp('2026-10-29 23:59:40')
        record, row = self.observation(added=start)
        self.stats.record(self.owner, [(record, row)], start)
        row['downloaded'] += 123
        self.stats.record(self.owner, [(record, row)], start + 30)
        site = next(x for x in self.stats.read(start + 30)['sites'] if x['key'] == 'hdhome')
        self.assertEqual(site['today_download'], 123)
        self.assertEqual(site['total_download'], 1123)

    def test_retention_bounds_points_but_preserves_totals(self):
        self.stats.record(self.owner, [self.observation()], self.now)
        self.stats.record(self.owner, [], self.now + 31 * 86400)
        data = self.stats.read(self.now + 31 * 86400)
        self.assertEqual(len(data['samples']), 5)
        self.assertEqual(data['tasks'], [])
        self.assertEqual(sum(x['total_download'] for x in data['sites']), 1000)

    def test_duplicate_or_backward_bucket_does_not_count_twice(self):
        record, row = self.observation()
        self.stats.record(self.owner, [(record, row)], self.now)
        row['downloaded'] = 9000
        self.assertFalse(self.stats.record(self.owner, [(record, row)], self.now))
        self.assertFalse(self.stats.record(self.owner, [(record, row)], self.now - 100))
        self.assertEqual(self.stats.read(self.now)['tasks'][0]['known_dl'], 1000)

    def test_owner_mismatch_fails_without_replacing_stats(self):
        self.stats.record(self.owner, [self.observation()], self.now)
        with self.assertRaises(ValueError):
            self.stats.record('d' * 32, [], self.now + 30)
        self.assertEqual(self.stats.read(self.now)['tasks'][0]['known_dl'], 1000)

    def test_page_is_read_only_and_missing_history_is_not_zero(self):
        self.assertIsNone(self.stats.read(self.now))
        self.assertFalse(self.stats.path.exists())
        self.stats.record(self.owner, [self.observation()], self.now)
        self.stats.record(self.owner, [self.observation()], self.now + 360)
        data = self.stats.read(self.now + 500)
        self.assertTrue(data['stale'])
        graph = chart(data['samples'])
        self.assertIn(None, [value for _, value in graph['props']['series'][0]['data']])
        before = self.stats.path.read_bytes()
        payload = page(data, self.now + 500)
        self.assertEqual(self.stats.path.read_bytes(), before)
        self.assertIn('VApexChart', json.dumps(payload))
        self.assertNotIn('<fixture>', json.dumps(graph))

    def test_unknown_and_nonfinite_counters_never_create_negative_flow(self):
        record, row = self.observation()
        self.stats.record(self.owner, [(record, row)], self.now)
        row.update(downloaded=None, uploaded=float('nan'), dlspeed=-1, upspeed=float('inf'))
        self.stats.record(self.owner, [(record, row)], self.now + 30)
        row.update(downloaded=1100, uploaded=600)
        self.stats.record(self.owner, [(record, row)], self.now + 60)
        data = self.stats.read(self.now + 60)
        self.assertEqual((data['tasks'][0]['known_dl'], data['tasks'][0]['known_ul']), (1100, 600))

    def test_initially_unknown_counter_is_baselined_when_first_available(self):
        record, row = self.observation(down=None, up=None)
        self.stats.record(self.owner, [(record, row)], self.now)
        row.update(downloaded=1234, uploaded=567)
        self.stats.record(self.owner, [(record, row)], self.now + 30)
        data = self.stats.read(self.now + 30)
        site = next(x for x in data['sites'] if x['key'] == 'hdhome')
        self.assertEqual((site['total_download'], site['total_upload']), (1234, 567))
        self.assertEqual((site['today_download'], site['today_upload']), (0, 0))


class TrafficPluginTests(Base):
    stub_app = contracts.ContractTests.stub_app
    load_plugin = contracts.ContractTests.load_plugin

    def test_sampler_only_reads_tagged_rows_and_exact_ownership(self):
        h = self.add()
        p = self.load_plugin()
        p.init_plugin({**self.c, 'enabled': False})
        p._journal.data = deepcopy(self.j.data)
        p._journal.save()
        row = self.qb.rows[h]
        row.update(downloaded=1234, uploaded=567, dlspeed=100, upspeed=20, name='owned')
        impostor = {**row, 'hash': 'f' * 40, 'name': 'tag alone is not ownership', 'downloaded': 999999}
        requests = []
        class Client:
            def torrents_info(inner, **kwargs):
                requests.append(kwargs)
                return [row, impostor]
        self.e.qb = QbPort(Client())
        p._engine = self.e
        before = p._journal.path.read_bytes()
        ops = list(self.qb.ops)
        calls = list(self.source.calls)
        p.sample_traffic()
        data = p._traffic.read()
        self.assertEqual(requests, [dict(tag='vertex')])
        self.assertEqual(len(data['tasks']), 1)
        self.assertEqual(data['tasks'][0]['known_dl'], 1234)
        self.assertEqual(p._journal.path.read_bytes(), before)
        self.assertEqual(self.qb.ops, ops)
        self.assertEqual(self.source.calls, calls)
        # Page rendering must consume local saved data, without another qB read.
        p.get_page()
        self.assertEqual(len(requests), 1)

    def test_stats_failure_and_cancel_cannot_mutate_lifecycle(self):
        self.add()
        p = self.load_plugin()
        p.init_plugin({**self.c, 'enabled': False})
        p._engine = self.e
        with patch.object(self.qb, 'statistics_snapshot', create=True, side_effect=RuntimeError('SECRET')):
            p.sample_traffic()
            self.assertEqual(p._traffic_error, 'RuntimeError')
            self.assertNotIn('SECRET', json.dumps(p.get_page()))
            p.stop_service()
            p.sample_traffic()
        self.assertFalse(p._traffic.path.exists())
