import subprocess
import unittest
from unittest.mock import patch

from arrayguard.collector import CollectionError
from arrayguard.raid import collect_status, parse_status, poll, status_command
from arrayguard.scheduler import Config, Host

# Synthetic fixture: no production identifiers or diagnostic dumps.
REPORT = '''ARRAYGUARD_STATUS:controller
Smart Array Demo in Slot 0 (Embedded)
   Controller Status: OK
   Cache Status: OK
   Battery/Capacitor Status: OK
ARRAYGUARD_STATUS:logical
   logicaldrive 1 (200 GB, RAID 1): OK
   logicaldrive 2 (400 GB, RAID 5): Recovering, 42.75% complete
ARRAYGUARD_STATUS:physical
   physicaldrive 1I:1:1 (port 1I:box 1:bay 1, 200 GB): Rebuilding
   physicaldrive 1I:1:2 (port 1I:box 1:bay 2, 200 GB): OK
ARRAYGUARD_STATUS:end
'''
HOST = Host('demo-a', 'root@192.0.2.10', 0)


class RaidTests(unittest.TestCase):
    def test_parse_multiple_drives(self):
        data = parse_status(REPORT)
        self.assertEqual(data['controller']['status'], 'OK')
        self.assertEqual(data['logical_drives'][1]['raid_level'], '5')
        self.assertTrue(data['logical_drives'][1]['rebuilding'])
        self.assertEqual(data['logical_drives'][1]['rebuild_percent'], 42.75)
        self.assertIsNone(data['logical_drives'][0]['rebuild_percent'])
        self.assertEqual(data['physical_drives'][0]['status'], 'Rebuilding')

    def test_missing_optional_and_unknown(self):
        data = parse_status(REPORT.replace('   Cache Status: OK\n', '')
                            .replace('Recovering, 42.75% complete', 'Recovering')
                            .replace('200 GB): OK', '200 GB): Unrecognized state'))
        self.assertIsNone(data['controller']['cache_status'])
        self.assertTrue(data['logical_drives'][1]['rebuilding'])
        self.assertIsNone(data['logical_drives'][1]['rebuild_percent'])
        self.assertEqual(data['physical_drives'][1]['status'], 'Unrecognized state')

    def test_non_rebuild_percentage(self):
        data = parse_status(REPORT.replace('Recovering', 'Transforming'))
        self.assertFalse(data['logical_drives'][1]['rebuilding'])
        self.assertIsNone(data['logical_drives'][1]['rebuild_percent'])

    def test_bad_response(self):
        for text in (REPORT.replace('ARRAYGUARD_STATUS:end', ''),
                     REPORT.replace('Controller Status: OK', 'Other: OK'),
                     REPORT.replace('42.75%', '102%'),
                     REPORT.replace('logicaldrive 2', 'logicaldrive 1'),
                     REPORT.replace('): Rebuilding', ') Rebuilding'),
                     REPORT.replace('ARRAYGUARD_STATUS:logical', 'ARRAYGUARD_STATUS:physical')):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_status(text)

    def test_readonly_ssh(self):
        command = status_command(HOST)
        self.assertIn('StrictHostKeyChecking=yes', command)
        self.assertIn('BatchMode=yes', command)
        self.assertIn('ctrl slot=0 ld all show status', command[-1])
        self.assertNotIn(' diag ', command[-1])
        self.assertNotIn(' modify ', command[-1])
        with self.assertRaises(ValueError):
            status_command(Host('demo', '-bad', 0))

    @patch('arrayguard.raid.subprocess.run')
    def test_success(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, REPORT.encode(), b'')
        self.assertEqual(collect_status(HOST)['controller']['status'], 'OK')

    @patch('arrayguard.raid.subprocess.run')
    def test_failure_and_timeout(self, run):
        run.return_value = subprocess.CompletedProcess([], 1, REPORT.encode(), b'error')
        with self.assertRaises(CollectionError):
            collect_status(HOST)
        run.side_effect = subprocess.TimeoutExpired('ssh', 30)
        with self.assertRaises(CollectionError):
            collect_status(HOST)

    def test_host_isolation(self):
        config = Config((HOST, Host('demo-b', 'root@192.0.2.20', 0)), 2, 900, 180)
        def collect(host, timeout):
            if host == HOST:
                raise CollectionError('timeout')
            return parse_status(REPORT)
        first, second = poll(config, collector=collect)
        self.assertTrue(first['stale'])
        self.assertNotIn('controller', first)
        self.assertFalse(second['stale'])
        self.assertEqual(second['logical_drives'][1]['rebuild_percent'], 42.75)
