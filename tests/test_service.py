import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.request import urlopen
from urllib.error import HTTPError, URLError
from zipfile import ZipFile

from arrayguard.service import Cache, Gate, api_payload, diagnostic_rows, metrics, status_code
from arrayguard.scheduler import Config, Host, Scheduler
from arrayguard.core import Snapshot
from test_core import snapshot
from test_raid import REPORT
from test_collector import XML
from arrayguard.raid import parse_status

CFG = Config((Host('demo-a', 'root@192.0.2.10', 0),), 1, 1, 5)


class ServiceTests(unittest.TestCase):
    def test_initial_stale_and_discovery(self):
        cache = Cache(CFG, 10, 10)
        data = cache.snapshot()
        self.assertTrue(data['hosts'][0]['raid']['stale'])
        self.assertIn('source="diagnostic"} 0', metrics(data))
        payload = api_payload(data)
        self.assertEqual(len(payload['discovery']), 1)
        values = next(iter(payload['values'].values()))
        self.assertEqual(values['raid_up'], 0)
        self.assertIsNone(values['raid_non_ok'])

    def test_stale_expiry_and_failure(self):
        tick = [0]
        cache = Cache(CFG, 10, 10, clock=lambda: tick[0])
        cache.update('raid', [dict(host='demo-a', stale=False, **parse_status(REPORT))])
        self.assertIn(' 42.75\n', metrics(cache.snapshot()))
        tick[0] = 11
        self.assertNotIn('arrayguard_rebuild_percent', metrics(cache.snapshot()))
        cache.update('raid', [dict(host='demo-a', stale=True, error='PRIVATE-ERROR')])
        raw = json.dumps(cache.snapshot())
        self.assertNotIn('PRIVATE-ERROR', raw)
        self.assertNotIn('logical_drives', raw)

    def test_diagnostic_export_baseline_and_high(self):
        i = iter([0, 15])
        def collect(**kw):
            offset = next(i)
            s = snapshot(offset, timeouts=offset * 2, read_ecc=None)
            return Snapshot(kw['host'], s.timestamp, s.disks)
        scheduler = Scheduler(CFG, collect)
        cache = Cache(CFG, 100, 100)
        cache.update('diagnostic', diagnostic_rows(scheduler))
        raw = metrics(cache.snapshot())
        self.assertIn('arrayguard_disk_assessment{host="demo-a",slot="0",controller="TEST-CONTROLLER",location="1I:1:7"} 3', raw)
        self.assertNotIn('metric="read_ecc"} 0\n', '\n'.join(x for x in raw.splitlines() if x.startswith('arrayguard_disk_error_count')))
        cache.update('diagnostic', diagnostic_rows(scheduler))
        data = cache.snapshot()
        raw = metrics(data)
        self.assertIn('arrayguard_disk_assessment{host="demo-a",slot="0",controller="TEST-CONTROLLER",location="1I:1:7"} 2', raw)
        self.assertNotIn('TEST-DISK', json.dumps(data))
        self.assertNotIn('192.0.2.10', json.dumps(data))
        self.assertEqual(next(iter(api_payload(data)['values'].values()))['diagnostic_high'], 1)

    def test_unknown_status_and_label_escaping(self):
        self.assertEqual(status_code('OK'), 0)
        self.assertEqual(status_code('Recovering, 1% complete'), 1)
        self.assertEqual(status_code('Failed'), 2)
        self.assertEqual(status_code(None), 3)
        cfg = Config((Host('a"\\\nb', 'lab', 0),), 1, 1, 5)
        self.assertIn('host="a\\"\\\\\\nb"', metrics(Cache(cfg, 1, 1).snapshot()))

    def test_gate_limit_and_no_overlap(self):
        cfg = Config((CFG.hosts[0], Host('demo-b', 'lab-b', 0)), 2, 1, 5)
        gate = Gate(cfg)
        active, total, maximum = {}, [0], [0]
        lock = threading.Lock()
        def job(name):
            with lock:
                active[name] = active.get(name, 0) + 1
                self.assertEqual(active[name], 1)
                total[0] += 1
                maximum[0] = max(maximum[0], total[0])
            time.sleep(.025)
            with lock:
                active[name] -= 1
                total[0] -= 1
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(gate.call, n, job, n) for n in ('demo-a', 'demo-a', 'demo-b', 'demo-b')]
            for f in futures:
                f.result()
        self.assertLessEqual(maximum[0], 2)

    def test_real_process_http_fake_ssh(self):
        # Exercise real subprocess, parser, SQLite, both pollers and HTTP over localhost.
        # Fake only the SSH executable; no access to real hosts or real reports.
        import socket
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with ZipFile(root / 'sample.zip', 'w') as archive:
                archive.writestr('ADUReport.xml', XML)
            (root / 'raid.txt').write_text(REPORT)
            (root / 'hosts.yaml').write_text('scheduler: {max_workers: 1, interval_seconds: 600, timeout_seconds: 5}\nhosts: [{name: demo-a, target: root@192.0.2.10, slot: 0}]\n')
            fake = root / 'ssh'
            fake.write_text('#!/bin/sh\ncase "$*" in\n*" diag "*) cat "$FAKE_ROOT/sample.zip";;\n*) cat "$FAKE_ROOT/raid.txt";;\nesac\n')
            fake.chmod(0o700)
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            env = {**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH'], 'FAKE_ROOT': str(root)}
            process = subprocess.Popen([sys.executable, '-m', 'arrayguard.service', '--config', str(root / 'hosts.yaml'), '--state', str(root / 'state.db'), '--port', str(port)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                base = f'http://127.0.0.1:{port}'
                for _ in range(100):
                    try:
                        with urlopen(base + '/readyz', timeout=1) as r:
                            if r.status == 200:
                                break
                    except (URLError, HTTPError, TimeoutError):
                        time.sleep(.05)
                else:
                    self.fail('Service did not become ready')
                with urlopen(base + '/metrics', timeout=1) as response:
                    text = response.read().decode()
                self.assertIn('arrayguard_rebuild_percent', text)
                self.assertIn('42.75', text)
                with urlopen(base + '/api/v1/status', timeout=1) as response:
                    data = json.load(response)
                self.assertEqual(data['hosts'][0]['diagnostic']['disk_count'], 1)
                self.assertNotIn('SYNTHETIC', json.dumps(data))
                self.assertTrue((root / 'state.db').exists())
                self.assertEqual((root / 'state.db').stat().st_mode & 0o777, 0o600)
            finally:
                process.terminate()
                try:
                    _, stderr = process.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    _, stderr = process.communicate()
                    self.fail('Service did not stop gracefully')
            self.assertEqual(process.returncode, 0, stderr.decode())
