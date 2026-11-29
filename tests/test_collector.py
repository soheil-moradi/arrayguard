import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile
from arrayguard.collector import collect, CollectionError, ssh_command, remote_command

XML = '''<ADUReport><MetaProperty id="Time Generated" value="Thursday January 01, 2026 1:00:00PM"/>
<Device deviceType="ArrayController" id="TEST"><Device deviceType="PhysicalDrive">
<MetaStructure id="Physical Drive Status"><MetaProperty id="Physical Port" value="1I"/>
<MetaProperty id="Physical Box" value="1"/><MetaProperty id="Physical Bay" value="7"/>
<MetaProperty id="Drive Serial Number" value="SYNTHETIC"/></MetaStructure>
</Device></Device></ADUReport>'''


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.output = self.directory / 'report.zip'
        self.sample = self.directory / 'sample.zip'
        with ZipFile(self.sample, 'w') as archive:
            archive.writestr('ADUReport.xml', XML)

    def collect(self):
        return collect(host='test-host', target='root@192.0.2.10', slot=0, output=self.output)

    def assert_no_partial(self):
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.directory.glob('.arrayguard-*')), [])

    def test_success(self):
        def run(command, **kwargs):
            kwargs['stdout'].write(self.sample.read_bytes())
            self.assertEqual(kwargs['timeout'], 180)
            self.assertIn('StrictHostKeyChecking=yes', command)
            return subprocess.CompletedProcess(command, 0, stderr=b'')
        with patch('arrayguard.collector.subprocess.run', side_effect=run):
            result = self.collect()
        self.assertEqual(result.host, 'test-host')
        self.assertEqual(len(result.disks), 1)
        self.assertEqual(self.output.read_bytes(), self.sample.read_bytes())
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.directory.glob('.arrayguard-*')), [])

    def test_ssh_failure(self):
        with patch('arrayguard.collector.subprocess.run', return_value=subprocess.CompletedProcess([], 255, stderr=b'Host key verification failed')):
            with self.assertRaisesRegex(CollectionError, 'Host key verification failed'):
                self.collect()
        self.assert_no_partial()

    def test_timeout(self):
        with patch('arrayguard.collector.subprocess.run', side_effect=subprocess.TimeoutExpired('ssh', 180)):
            with self.assertRaisesRegex(CollectionError, 'timed out'):
                self.collect()
        self.assert_no_partial()

    def test_corrupt_zip(self):
        def run(command, **kwargs):
            kwargs['stdout'].write(b'not a ZIP')
            return subprocess.CompletedProcess(command, 0, stderr=b'')
        with patch('arrayguard.collector.subprocess.run', side_effect=run):
            with self.assertRaises(CollectionError):
                self.collect()
        self.assert_no_partial()

    def test_existing_output(self):
        self.output.write_bytes(b'keep me')
        with patch('arrayguard.collector.subprocess.run') as run:
            with self.assertRaisesRegex(CollectionError, 'already exists'):
                self.collect()
            run.assert_not_called()
        self.assertEqual(self.output.read_bytes(), b'keep me')

    def test_invalid_inputs(self):
        for target in ('-oProxyCommand=bad', 'root@host;id', 'root@host\nwhoami'):
            with self.assertRaises(ValueError):
                ssh_command(target, 0)
        with self.assertRaises(ValueError):
            remote_command(-1)

    def test_remote_shell_success_and_cleanup(self):
        fake = self.directory / 'ssacli'
        fake.write_text('#!/bin/sh\nset -eu\n[ "$1 $2 $3" = "ctrl slot=7 diag" ]\ncp "$SAMPLE" "${4#file=}"\necho diagnostic message\n')
        fake.chmod(0o700)
        with patch('arrayguard.collector.SSACLI', str(fake)), patch('arrayguard.collector.uuid.uuid4') as uid:
            uid.return_value.hex = '1234567890abcdef1234567890abcdef'
            command = remote_command(7).replace('/tmp/arrayguard-', str(self.directory / 'arrayguard-'))
        result = subprocess.run(['sh', '-c', command], capture_output=True,
                                env={**os.environ, 'SAMPLE': str(self.sample)}, check=True)
        self.assertEqual(result.stdout, self.sample.read_bytes())
        self.assertIn(b'diagnostic message', result.stderr)
        self.assertFalse((self.directory / 'arrayguard-1234567890abcdef1234567890abcdef').exists())

    def test_remote_shell_failure_cleanup(self):
        fake = self.directory / 'ssacli'
        fake.write_text('#!/bin/sh\ntouch "${4#file=}"\nexit 9\n')
        fake.chmod(0o700)
        with patch('arrayguard.collector.SSACLI', str(fake)), patch('arrayguard.collector.uuid.uuid4') as uid:
            uid.return_value.hex = '1234567890abcdef1234567890abcdef'
            command = remote_command(0).replace('/tmp/arrayguard-', str(self.directory / 'arrayguard-'))
        result = subprocess.run(['sh', '-c', command], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b'')
        self.assertFalse((self.directory / 'arrayguard-1234567890abcdef1234567890abcdef').exists())
