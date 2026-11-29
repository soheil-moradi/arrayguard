import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zipfile import ZipFile
from arrayguard.core import Disk, Snapshot, compare, parse, COUNTERS


def snapshot(offset, serial='TEST-DISK', **updates):
    counters = dict.fromkeys([*COUNTERS.values(), 'errors_logged'], 0)
    counters.update(updates)
    d = Disk('TEST-CONTROLLER', '1I:1:7', serial, counters)
    return Snapshot('test-host', datetime(2026, 1, 1) + timedelta(minutes=offset), {(d.controller,d.location): d})

class CoreTests(unittest.TestCase):
    def test_growth(self):
        r = compare(snapshot(0), snapshot(15, timeouts=34, errors_logged=48))[0]
        self.assertEqual(r['assessment'], 'high')
        self.assertEqual(r['delta']['timeouts'], 34)
    def test_historical(self):
        r = compare(snapshot(0, hard_read=154), snapshot(15, hard_read=154))[0]
        self.assertEqual(r['assessment'], 'watch')
    def test_replacement(self):
        r = compare(snapshot(0, timeouts=900), snapshot(15, serial='NEW'))[0]
        self.assertEqual(r['event'], 'replacement')
        self.assertIsNone(r['delta']['timeouts'])
    def test_decrease(self):
        r = compare(snapshot(0, timeouts=900), snapshot(15, timeouts=1))[0]
        self.assertIn('timeouts', r['counter_decreases'])
        self.assertEqual(r['assessment'], 'unknown')
    def test_unsupported(self):
        r = compare(snapshot(0), snapshot(15, timeouts=None))[0]
        self.assertEqual(r['assessment'], 'unknown')
    def test_wrong_order(self):
        with self.assertRaises(ValueError): compare(snapshot(15), snapshot(0))
    def test_cross_host(self):
        a = snapshot(0)
        b = snapshot(15)
        with self.assertRaises(ValueError): compare(a, Snapshot('other', b.timestamp, b.disks))
    def test_missing(self):
        a = snapshot(0)
        r = compare(a, Snapshot(a.host, a.timestamp+timedelta(minutes=15), {}))[0]
        self.assertEqual(r['event'], 'missing_disk')
    def test_synthetic_xml(self):
        xml = '''<ADUReport><MetaProperty id="Time Generated" value="Thursday January 01, 2026 1:00:00PM"/>
        <Device deviceType="ArrayController" id="TEST"><Device deviceType="PhysicalDrive">
        <MetaStructure id="Physical Drive Status"><MetaProperty id="Physical Port" value="1I"/>
        <MetaProperty id="Physical Box" value="0x01"/><MetaProperty id="Physical Bay" value="0x07"/>
        <MetaProperty id="Drive Serial Number" value="SYNTHETIC"/></MetaStructure>
        <MetaStructure id="Monitor and Performance Statistics (Since Factory)">
        <MetaProperty id="Read Errors Hard" value="0x00000002"/><MetaProperty id="Other Time Outs" value="0xffff"/>
        </MetaStructure></Device></Device></ADUReport>'''
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'sample.zip'
            with ZipFile(path,'w') as z: z.writestr('ADUReport.xml',xml)
            disk=next(iter(parse(path,'test').disks.values()))
            self.assertEqual(disk.counters['hard_read'],2)
            self.assertIsNone(disk.counters['timeouts'])
            self.assertIsNone(disk.counters['errors_logged'])
