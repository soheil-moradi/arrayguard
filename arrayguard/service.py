"""Cached monitoring endpoints and coordinated polling for the ArrayGuard pilot."""
import argparse
import copy
import hashlib
import json
import logging
import math
import signal
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .collector import CollectionError, collect
from .raid import collect_status, poll
from .scheduler import Scheduler, load_config, positive
from .state import StateStore

LOG = logging.getLogger('arrayguard')
ASSESSMENTS = {'no_rule_triggered': 0, 'watch': 1, 'high': 2, 'unknown': 3}


class Gate:
    """One SSH operation per configured host; shared concurrency across both pollers."""
    def __init__(self, config, stop=None):
        self.stop = stop
        self.slots = threading.BoundedSemaphore(config.max_workers)
        self.hosts = {h.name: threading.Lock() for h in config.hosts}

    def call(self, host_name, function, *args, **kwargs):
        with self.hosts[host_name], self.slots:
            if self.stop is not None and self.stop.is_set():
                raise CollectionError("Service stopping")
            return function(*args, **kwargs)


def stable_id(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


def status_code(status):
    if status is None:
        return 3
    token = status.lower().strip()
    if token == 'ok':
        return 0
    if token.startswith(('recovering', 'rebuilding', 'ready for recovery', 'interim recovery', 'degraded')):
        return 1
    if token.startswith(('failed', 'failure', 'predictive failure', 'not ok', 'critical')):
        return 2
    return 3


class Cache:
    def __init__(self, config, diag_age, raid_age, clock=time.monotonic):
        self.hosts = {h.name: h.slot for h in config.hosts}
        self.max_age = {'diagnostic': diag_age, 'raid': raid_age}
        self.clock = clock
        self.lock = threading.Lock()
        self.data = {k: {} for k in self.max_age}

    def update(self, source, rows):
        with self.lock:
            for row in rows:
                name = row['host']
                if name not in self.hosts:
                    raise ValueError('Unexpected host in collection')
                # Never publish SSH error text, targets, serial numbers or raw reports.
                row = {k: v for k, v in row.items() if k != 'error'}
                old = self.data[source].get(name)
                previous_success = old[1] if old else None
                now = self.clock()
                stamp = row.get('last_success' if source == 'diagnostic' else 'collected_at')
                if not row['stale'] and stamp:
                    elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()
                    now -= max(0, elapsed)
                self.data[source][name] = (copy.deepcopy(row), previous_success if row['stale'] else now)

    def snapshot(self):
        with self.lock:
            now = self.clock()
            hosts = []
            for name, slot in self.hosts.items():
                host = {'host': name, 'slot': slot}
                for source, records in self.data.items():
                    record = records.get(name)
                    if record is None:
                        row = {'status': 'pending', 'stale': True, 'age_seconds': None}
                    else:
                        row, success = record
                        row = copy.deepcopy(row)
                        age = None if success is None else max(0, now - success)
                        row['age_seconds'] = age
                        row['stale'] = row['stale'] or age is None or age > self.max_age[source]
                    if row['stale']:
                        # Do not serve obsolete hardware values as current.
                        row = {k: v for k, v in row.items() if k in
                               ('status', 'stale', 'age_seconds', 'last_success', 'collected_at', 'paused')}
                    host[source] = row
                hosts.append(host)
        return {'hosts': hosts}


def diagnostic_rows(scheduler):
    rows = scheduler.cycle()
    for row in rows:
        if row['stale']:
            continue
        snapshot = scheduler.baselines[row['host']]
        row['disks'] = [dict(controller=d.controller, location=d.location,
                             counters=d.counters) for d in snapshot.disks.values()]
    return rows


def escape_label(value):
    return str(value).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')


def metrics(data):
    samples = {}
    def add(name, value, **labels):
        if value is None or not math.isfinite(value):
            return
        label = ','.join(f'{key}="{escape_label(v)}"' for key, v in labels.items())
        samples.setdefault('arrayguard_' + name, []).append(f'{"{" + label + "}" if label else ""} {value}')
    for host in data['hosts']:
        base = dict(host=host['host'], slot=host['slot'])
        for source in ('diagnostic', 'raid'):
            row = host[source]
            add('collection_up', int(not row['stale']), **base, source=source)
            add('collection_age_seconds', row.get('age_seconds'), **base, source=source)
        diag, raid = host['diagnostic'], host['raid']
        add('diagnostic_paused', int(diag.get('status') == 'paused' or diag.get('paused', False)), **base)
        if not diag['stale']:
            add('disk_count', diag['disk_count'], **base)
            add('diagnostic_baseline', int(diag.get('status') == 'baseline'), **base)
            for disk in diag.get('disks', []):
                labels = dict(base, controller=disk['controller'], location=disk['location'])
                for name, value in disk['counters'].items():
                    add('disk_counter_available', int(value is not None), **labels, metric=name)
                    # Gauge: drive replacement/reset can decrease a bay's cumulative value.
                    add('disk_error_count', value, **labels, metric=name)
            for finding in diag.get('findings', []) or [dict(controller=d['controller'], location=d['location'], assessment='unknown', event='baseline', incomplete=True) for d in diag.get('disks', [])]:
                labels = dict(base, controller=finding['controller'], location=finding['location'])
                add('disk_assessment', ASSESSMENTS.get(finding['assessment'], 3), **labels)
                add('disk_incomplete', int(finding.get('incomplete', True)), **labels)
                add('disk_missing', int(finding['event'] == 'missing_disk'), **labels)
        if not raid['stale']:
            for component, value in raid['controller'].items():
                add('controller_status', status_code(value), **base, component=component)
            for disk in raid['physical_drives']:
                add('physical_drive_status', status_code(disk['status']), **base, location=disk['id'])
            for drive in raid['logical_drives']:
                labels = dict(base, logical_drive=drive['id'])
                add('logical_drive_status', status_code(drive['status']), **labels)
                add('rebuilding', int(drive['rebuilding']), **labels)
                add('rebuild_percent', drive['rebuild_percent'], **labels)
    return ''.join(f'# TYPE {name} gauge\n' + ''.join(f'{name}{s}\n' for s in values)
                   for name, values in sorted(samples.items()))


def api_payload(data):
    """Stable safe keys for Zabbix dependent items; discovery only from fresh inventories."""
    data = copy.deepcopy(data)
    discovery, values = [], {}
    disk_discovery, disk_values = [], {}
    raid_disk_discovery, raid_disk_values = [], {}
    logical_discovery, logical_values = [], {}
    for host in data['hosts']:
        name, slot = host['host'], host['slot']
        key = stable_id(name, slot)
        discovery.append({'{#ID}': key, '{#HOST}': name, '{#SLOT}': str(slot)})
        diag, raid = host['diagnostic'], host['raid']
        values[key] = {'diagnostic_up': int(not diag['stale']), 'raid_up': int(not raid['stale']),
                       'diagnostic_age': diag.get('age_seconds'), 'raid_age': raid.get('age_seconds'),
                       'diagnostic_high': None if diag['stale'] or diag.get('status') != 'analyzed' else sum(f['assessment'] == 'high' for f in diag.get('findings', [])),
                       'diagnostic_unknown': None if diag['stale'] else (diag['disk_count'] if diag.get('status') == 'baseline' else sum(f.get('incomplete', True) for f in diag.get('findings', []))),
                       'diagnostic_watch': None if diag['stale'] or diag.get('status') != 'analyzed' else sum(f['assessment'] == 'watch' for f in diag.get('findings', [])),
                       'diagnostic_missing': None if diag['stale'] or diag.get('status') != 'analyzed' else sum(f['event'] == 'missing_disk' for f in diag.get('findings', [])),
                       'raid_non_ok': None if raid['stale'] else sum(status_code(v) != 0 for v in raid['controller'].values()) + sum(status_code(d['status']) != 0 for d in raid['logical_drives'] + raid['physical_drives']),
                       'rebuild_active': None if raid['stale'] else int(any(d['rebuilding'] for d in raid['logical_drives'])),
                       'rebuild_percent': None if raid['stale'] else min((d['rebuild_percent'] for d in raid['logical_drives'] if d['rebuilding'] and d['rebuild_percent'] is not None), default=None)}
        if not diag['stale']:
            current = {(d['controller'], d['location']): d for d in diag.get('disks', [])}
            findings = {(f['controller'], f['location']): f for f in diag.get('findings', [])}
            for controller, location in sorted(current.keys() | findings.keys()):
                disk_key = stable_id(name, slot, controller, location)
                disk_discovery.append({'{#ID}': disk_key, '{#HOST}': name, '{#LOCATION}': location})
                f = findings.get((controller, location), {})
                d = current.get((controller, location), {})
                disk_values[disk_key] = {'assessment': ASSESSMENTS.get(f.get('assessment'), 3),
                                         'incomplete': int(f.get('incomplete', True)),
                                         'missing': int(f.get('event') == 'missing_disk'),
                                         'counters': d.get('counters', {})}
        if not raid['stale']:
            for disk in raid['physical_drives']:
                disk_key = stable_id(name, slot, disk['id'])
                raid_disk_discovery.append({'{#ID}': disk_key, '{#HOST}': name, '{#LOCATION}': disk['id']})
                raid_disk_values[disk_key] = {'status': status_code(disk['status'])}
            for drive in raid['logical_drives']:
                drive_key = stable_id(name, slot, drive['id'])
                logical_discovery.append({'{#ID}': drive_key, '{#HOST}': name, '{#LOCATION}': drive['id']})
                logical_values[drive_key] = {'status': status_code(drive['status']), 'rebuilding': int(drive['rebuilding']), 'rebuild_percent': drive['rebuild_percent']}
    data.update(discovery=discovery, values=values, disk_discovery=disk_discovery,
                disk_values=disk_values, raid_disk_discovery=raid_disk_discovery,
                raid_disk_values=raid_disk_values, logical_discovery=logical_discovery,
                logical_values=logical_values)
    return data


def handler_for(cache):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = cache.snapshot()
            if self.path == '/metrics':
                body, kind, code = metrics(data), 'text/plain; version=0.0.4; charset=utf-8', 200
            elif self.path == '/api/v1/status':
                body, kind, code = json.dumps(api_payload(data), allow_nan=False), 'application/json', 200
            elif self.path in ('/healthz', '/readyz'):
                ready = all(not h[s]['stale'] for h in data['hosts'] for s in ('diagnostic', 'raid'))
                code = 200 if self.path == '/healthz' or ready else 503
                body, kind = json.dumps({'ready': ready}), 'application/json'
            else:
                body, kind, code = 'Not found\n', 'text/plain', 404
            raw = body.encode()
            self.send_response(code)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass
    return Handler


def run(config, state, bind, port, raid_interval, raid_timeout, diag_age, raid_age):
    stop = threading.Event()
    failed = threading.Event()
    gate = Gate(config, stop)
    cache = Cache(config, diag_age, raid_age)
    server = ThreadingHTTPServer((bind, port), handler_for(cache))
    server.daemon_threads = True
    def shutdown(*_):
        stop.set()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, shutdown)
    def raid_loop():
        try:
            while not stop.is_set():
                rows = poll(config, raid_timeout, collector=lambda h, t: gate.call(h.name, collect_status, h, t))
                cache.update('raid', rows)
                if stop.wait(raid_interval):
                    break
        except Exception:
            LOG.error('RAID polling loop stopped unexpectedly')
            failed.set()
            stop.set()
    def diag_collect(**kwargs):
        return gate.call(kwargs['host'], collect, **kwargs)
    threads = []
    try:
        with_store = StateStore(state)
        try:
            scheduler = Scheduler(config, collector=diag_collect, store=with_store)
            for target in (server.serve_forever, raid_loop):
                thread = threading.Thread(target=target)
                thread.start()
                threads.append(thread)
            LOG.info('Monitoring service started')
            while not stop.is_set():
                cache.update('diagnostic', diagnostic_rows(scheduler))
                if stop.wait(config.interval_seconds):
                    break
        finally:
            with_store.close()
    finally:
        stop.set()
        if threads:
            server.shutdown()
        server.server_close()
        for thread in threads:
            thread.join()
    return int(failed.is_set())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=9108)
    parser.add_argument('--raid-interval', type=int, default=60)
    parser.add_argument('--raid-timeout', type=int, default=30)
    parser.add_argument('--diagnostic-max-age', type=int)
    parser.add_argument('--raid-max-age', type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        config = load_config(args.config)
        positive(args.port, 'port', 65535)
        positive(args.raid_interval, 'raid interval')
        positive(args.raid_timeout, 'raid timeout')
        diag_age = args.diagnostic_max_age if args.diagnostic_max_age is not None else 2 * config.interval_seconds + config.timeout_seconds
        raid_age = args.raid_max_age if args.raid_max_age is not None else 2 * args.raid_interval + args.raid_timeout
        positive(diag_age, 'diagnostic max age')
        positive(raid_age, 'raid max age')
        return run(config, args.state, args.bind, args.port, args.raid_interval, args.raid_timeout, diag_age, raid_age)
    except Exception:
        # Do not put configuration, targets, or SSH stderr into container logs.
        LOG.error('Service failed; check config, state permissions/lock and port locally')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
