import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from arrayguard.collector import CollectionError
from arrayguard.core import Snapshot
from arrayguard.scheduler import Config, Host, Scheduler, load_config
from test_core import snapshot


class SchedulerTests(unittest.TestCase):
    def test_config(self):
        config = load_config(Path(__file__).resolve().parents[1] / 'hosts.example.yaml')
        self.assertEqual(len(config.hosts), 2)
        self.assertEqual(config.max_workers, 2)

    def test_duplicate_endpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hosts.yaml'
            path.write_text('hosts:\n- {name: a, target: root@lab, slot: 0}\n- {name: b, target: other@lab, slot: 0}\n')
            with self.assertRaises(ValueError):
                load_config(path)

    def test_invalid_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hosts.yaml'
            for content in ('hosts: []', 'scheduler: {max_workers: 0}\nhosts: []',
                            'hosts: [{name: a, target: lab, slot: true}]'):
                path.write_text(content)
                with self.assertRaises(ValueError):
                    load_config(path)

    def test_disabled_host(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'hosts.yaml'
            path.write_text('hosts:\n- {name: a, target: lab-a, slot: 0, enabled: false}\n- {name: b, target: lab-b, slot: 0}\n')
            self.assertEqual([h.name for h in load_config(path).hosts], ['b'])

    def setUp(self):
        self.config = Config((Host('test-host', 'lab-a', 0), Host('other', 'lab-b', 0)), 2, 1, 5)

    def test_two_cycles_and_cleanup(self):
        paths, calls = [], {}
        def fake(**kwargs):
            host = kwargs['host']
            paths.append(kwargs['output'])
            kwargs['output'].write_bytes(b'synthetic')
            count = calls.get(host, 0)
            calls[host] = count + 1
            s = snapshot(count * 15, timeouts=count * 20)
            return Snapshot(host, s.timestamp, s.disks)
        runner = Scheduler(self.config, fake)
        self.assertEqual([r['status'] for r in runner.cycle()], ['baseline', 'baseline'])
        results = runner.cycle()
        self.assertTrue(all(r['findings'][0]['assessment'] == 'high' for r in results))
        self.assertTrue(all('serial' not in r['findings'][0] for r in results))
        self.assertTrue(all(not p.parent.exists() for p in paths))

    def test_failure_preserves_baseline_and_other_host(self):
        calls = {}
        def fake(**kwargs):
            host = kwargs['host']
            count = calls.get(host, 0)
            calls[host] = count + 1
            if host == 'test-host' and count == 1:
                raise CollectionError('SSH failure')
            s = snapshot(count * 15, timeouts=count * 20)
            return Snapshot(host, s.timestamp, s.disks)
        runner = Scheduler(self.config, fake)
        runner.cycle()
        results = runner.cycle()
        self.assertTrue(results[0]['stale'])
        self.assertEqual(results[1]['status'], 'analyzed')
        self.assertEqual(runner.baselines['test-host'].timestamp, snapshot(0).timestamp)
        self.assertEqual(runner.cycle()[0]['findings'][0]['assessment'], 'high')

    def test_timeout_pauses_host(self):
        cfg = Config(self.config.hosts[:1], 1, 1, 5)
        fake = Mock(side_effect=CollectionError('Collection timed out after 5s'))
        runner = Scheduler(cfg, fake)
        self.assertEqual(runner.cycle()[0]['status'], 'error')
        self.assertEqual(runner.cycle()[0]['status'], 'paused')
        self.assertEqual(fake.call_count, 1)

    def test_parallel_hosts(self):
        barrier = threading.Barrier(2, timeout=3)
        def fake(**kwargs):
            barrier.wait()
            s = snapshot(0)
            return Snapshot(kwargs['host'], s.timestamp, s.disks)
        self.assertEqual([r['status'] for r in Scheduler(self.config, fake).cycle()], ['baseline', 'baseline'])

    def test_repeated_timestamp_is_stale(self):
        cfg = Config(self.config.hosts[:1], 1, 1, 5)
        runner = Scheduler(cfg, Mock(return_value=snapshot(0)))
        runner.cycle()
        self.assertTrue(runner.cycle()[0]['stale'])
