"""Parse HPE ADU snapshots and compare counters; no network or hardware writes."""
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile
from defusedxml.ElementTree import fromstring

FACTORY = 'Monitor and Performance Statistics (Since Factory)'
COUNTERS = {
    'Read Errors Hard': 'hard_read', 'Write Errors Hard': 'hard_write',
    'Read Errors Retry Recovered': 'read_retry', 'Read Errors ECC Corrected': 'read_ecc',
    'Write Errors Retry Recovered': 'write_retry', 'Other Time Outs': 'timeouts',
    'Predictive Failure Errors': 'predictive', 'Media Failures': 'media',
    'Hardware Errors': 'hardware', 'Aborted Command Failures': 'aborted',
    'Bus Faults': 'bus_faults',
}
SEVERE = ('hard_read', 'hard_write', 'predictive', 'media', 'hardware')
MAX_XML = 64 * 1024 * 1024

@dataclass(frozen=True)
class Disk:
    controller: str
    location: str
    serial: str
    counters: dict[str, int | None]

@dataclass(frozen=True)
class Snapshot:
    host: str
    timestamp: datetime  # Report-local time; compare only reports from same host/timezone.
    disks: dict[tuple[str, str], Disk]

def fields(node, name):
    section = node.find(f"MetaStructure[@id='{name}']")
    return {} if section is None else {p.get('id'): p for p in section.findall('MetaProperty')}

def value(props, key):
    return props[key].get('value', '').strip() if key in props else ''

def number(props, key):
    raw = value(props, key)
    try:
        n = int(raw, 16 if raw.lower().startswith('0x') else 10)
        # Conservative policy for all-ones hexadecimal fields, pending vendor validation.
        if raw.lower().startswith('0x') and raw[2:] and set(raw[2:].lower()) == {'f'}:
            return None
        return n if n >= 0 else None
    except ValueError:
        return None

def parse(path: Path, host: str) -> Snapshot:
    with ZipFile(path) as z:
        entries = [i for i in z.infolist() if i.filename == 'ADUReport.xml']
        if len(entries) != 1 or entries[0].file_size > MAX_XML:
            raise ValueError('Missing, duplicate, or oversized ADUReport.xml')
        root = fromstring(z.read(entries[0]))
    if root.tag != 'ADUReport':
        raise ValueError('Unsupported report root')
    stamp = root.find("MetaProperty[@id='Time Generated']")
    if stamp is None:
        raise ValueError('Missing report time')
    timestamp = datetime.strptime(stamp.get('value', ''), '%A %B %d, %Y %I:%M:%S%p')
    disks = {}
    for ctrl in root.findall("Device[@deviceType='ArrayController']"):
        cid = ctrl.get('id')
        if not cid:
            raise ValueError('Missing controller identity')
        for node in ctrl.iter('Device'):
            if node.get('deviceType') != 'PhysicalDrive':
                continue
            status = fields(node, 'Physical Drive Status')
            port, box, bay = value(status, 'Physical Port'), number(status, 'Physical Box'), number(status, 'Physical Bay')
            serial = value(status, 'Drive Serial Number')
            if not port or box is None or bay is None or not serial:
                raise ValueError('Missing physical drive identity')
            stats = fields(node, FACTORY)
            log = fields(node, 'Serial SCSI Physical Drive Error Log')
            counters = {metric: number(stats, field) for field, metric in COUNTERS.items()}
            counters['errors_logged'] = number(log, 'Errors Logged')
            location = f'{port}:{box}:{bay}'
            key = (cid, location)
            if key in disks:
                raise ValueError('Duplicate drive location')
            disks[key] = Disk(cid, location, serial, counters)
    if not disks:
        raise ValueError('No supported physical drives found')
    return Snapshot(host, timestamp, disks)

def compare(previous: Snapshot, current: Snapshot, *, timeout_limit=10, log_limit=20):
    if previous.host != current.host:
        raise ValueError('Cannot compare different hosts')
    minutes = (current.timestamp - previous.timestamp).total_seconds() / 60
    if minutes <= 0:
        raise ValueError('Snapshots must be strictly chronological')
    results = []
    for key, disk in current.disks.items():
        old = previous.disks.get(key)
        event = 'same_disk' if old and old.serial == disk.serial else ('replacement' if old else 'new_disk')
        delta = {}
        reset = []
        for metric, n in disk.counters.items():
            before = old.counters.get(metric) if event == 'same_disk' else None
            if before is not None and n is not None and n < before:
                reset.append(metric)
            delta[metric] = n - before if before is not None and n is not None and n >= before else None
        alerts = []
        for metric in SEVERE:
            if (delta[metric] or 0) > 0:
                alerts.append(f'new_{metric}')
        # Illustrative rate thresholds, not HPE-defined failure criteria.
        for metric, threshold in [('timeouts', timeout_limit), ('errors_logged', log_limit)]:
            if delta[metric] is not None and delta[metric] * 15 / minutes >= threshold:
                alerts.append(f'rapid_{metric}')
        history = [m for m in SEVERE if (disk.counters[m] or 0) > 0]
        required = (*SEVERE, 'timeouts', 'errors_logged')
        incomplete = any(disk.counters[m] is None or delta[m] is None for m in required)
        assessment = ('high' if alerts else 'watch' if history else 'unknown' if incomplete else 'no_rule_triggered')
        results.append(dict(host=current.host, controller=disk.controller, location=disk.location,
                            serial=disk.serial, event=event, assessment=assessment, alerts=alerts,
                            historical_errors=history, counter_decreases=reset, incomplete=incomplete,
                            counters=disk.counters, delta=delta, minutes=minutes))
    for key in previous.disks.keys() - current.disks.keys():
        old = previous.disks[key]
        results.append(dict(host=current.host, controller=old.controller, location=old.location,
                            serial=old.serial, event='missing_disk', assessment='unknown', alerts=['missing_disk']))
    return results
