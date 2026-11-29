import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from arrayguard.collector import CollectionError
from arrayguard.scheduler import Config, Host, Scheduler
from arrayguard.state import StateStore
from test_core import snapshot


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.db'
        self.host = Host('test-host', 'lab-a', 0)
        self.config = Config((self.host,), 1, 1, 5)

    def run_cycle(self, value):
        store = StateStore(self.path)
        try:
            return Scheduler(self.config, Mock(side_effect=[value]), store).cycle()[0]
        finally:
            store.close()

    def test_restart_delta(self):
        self.assertEqual(self.run_cycle(snapshot(0))['status'], 'baseline')
        result = self.run_cycle(snapshot(15, timeouts=30))
        self.assertEqual(result['status'], 'analyzed')
        self.assertEqual(result['findings'][0]['assessment'], 'high')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_failure_preserves_state_and_marks_stale(self):
        first = self.run_cycle(snapshot(0))
        result = self.run_cycle(CollectionError('SSH failure'))
        self.assertTrue(result['stale'])
        self.assertEqual(result['last_success'], first['last_success'])
        store = StateStore(self.path)
        try:
            self.assertEqual(store.load(self.host)[0], snapshot(0))
            last, success = store.db.execute('SELECT last_result,successful_result FROM host_state').fetchone()
            self.assertTrue(json.loads(last)['stale'])
            self.assertFalse(json.loads(success)['stale'])
        finally:
            store.close()
        self.assertEqual(self.run_cycle(snapshot(15, timeouts=30))['findings'][0]['assessment'], 'high')

    def test_timeout_survives_restart_and_resume(self):
        self.run_cycle(snapshot(0))
        self.run_cycle(CollectionError('Collection timed out after 5s'))
        store = StateStore(self.path)
        try:
            fake = Mock(return_value=snapshot(15))
            self.assertEqual(Scheduler(self.config, fake, store).cycle()[0]['status'], 'paused')
            fake.assert_not_called()
            store.resume(self.host)
            self.assertEqual(Scheduler(self.config, fake, store).cycle()[0]['status'], 'analyzed')
        finally:
            store.close()

    def test_unknown_explains_unavailable_and_reset(self):
        self.run_cycle(snapshot(0, timeouts=8))
        finding = self.run_cycle(snapshot(15, timeouts=1, hard_read=None))['findings'][0]
        self.assertEqual(finding['assessment'], 'unknown')
        self.assertTrue(finding['incomplete'])
        self.assertIn('hard_read', finding['unavailable_counters'])
        self.assertIn('timeouts', finding['unavailable_deltas'])
        self.assertIn('timeouts', finding['counter_decreases'])

    def test_only_latest_row_and_replacement(self):
        self.run_cycle(snapshot(0))
        self.run_cycle(snapshot(15))
        result = self.run_cycle(snapshot(30, serial='REPLACEMENT'))
        self.assertEqual(result['findings'][0]['event'], 'replacement')
        store = StateStore(self.path)
        try:
            self.assertEqual(store.db.execute('SELECT count(*) FROM host_state').fetchone()[0], 1)
            self.assertEqual(store.load(self.host)[0], snapshot(30, serial='REPLACEMENT'))
        finally:
            store.close()

    def test_changed_target_rejected(self):
        self.run_cycle(snapshot(0))
        store = StateStore(self.path)
        try:
            with self.assertRaises(ValueError):
                store.load(Host('test-host', 'lab-b', 0))
        finally:
            store.close()

    def test_single_owner(self):
        store = StateStore(self.path)
        try:
            with self.assertRaises(ValueError):
                StateStore(self.path)
        finally:
            store.close()

    def test_insecure_mode_rejected(self):
        self.path.touch(mode=0o644)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            StateStore(self.path)

    def test_invalid_timestamp_does_not_replace_state(self):
        self.run_cycle(snapshot(15))
        self.assertTrue(self.run_cycle(snapshot(0))['stale'])
        self.assertEqual(self.run_cycle(snapshot(30, timeouts=20))['findings'][0]['assessment'], 'high')
