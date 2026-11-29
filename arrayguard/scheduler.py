"""Bounded multi-host collection with optional persistent baselines (pilot runner)."""
import argparse
import json
import sqlite3
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

from .collector import CollectionError, collect, ssh_command
from .core import Snapshot, compare
from .state import StateStore


@dataclass(frozen=True)
class Host:
    name: str
    target: str
    slot: int
    identity_file: Path | None = None


@dataclass(frozen=True)
class Config:
    hosts: tuple[Host, ...]
    max_workers: int
    interval_seconds: int
    timeout_seconds: int


def mapping(value, allowed):
    if not isinstance(value, dict) or set(value) - allowed:
        raise ValueError(f'Expected mapping with keys from {sorted(allowed)}')
    return value


def positive(value, label, maximum=None):
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        raise ValueError(f'Invalid positive integer: {label}')
    return value


def load_config(path: Path) -> Config:
    data = mapping(yaml.safe_load(path.read_text(encoding='utf-8')), {'scheduler', 'hosts'})
    settings = mapping(data.get('scheduler', {}), {'max_workers', 'interval_seconds', 'timeout_seconds'})
    workers = positive(settings.get('max_workers', 2), 'max_workers', 64)
    interval = positive(settings.get('interval_seconds', 900), 'interval_seconds')
    timeout = positive(settings.get('timeout_seconds', 180), 'timeout_seconds')
    entries = data.get('hosts')
    if not isinstance(entries, list) or not entries:
        raise ValueError('hosts must be a nonempty list')
    hosts, names, targets = [], set(), set()
    for entry in entries:
        item = mapping(entry, {'name', 'target', 'slot', 'identity_file', 'enabled'})
        enabled = item.get('enabled', True)
        if type(enabled) is not bool:
            raise ValueError('enabled must be boolean')
        name, target, slot = item.get('name'), item.get('target'), item.get('slot')
        if not isinstance(name, str) or not name.strip() or name != name.strip():
            raise ValueError('Each host needs a stable nonempty name')
        if not isinstance(target, str):
            raise ValueError('Each host needs an SSH target')
        identity = item.get('identity_file')
        if identity is not None and (not isinstance(identity, str) or not identity.strip()):
            raise ValueError('identity_file must be a nonempty path')
        identity = Path(identity).expanduser() if identity else None
        # Validate using the existing collector, without executing the command.
        ssh_command(target, slot, identity)
        # Reject duplicate targets even with different SSH usernames. Distinct aliases
        # for the same endpoint are an operator configuration error.
        endpoint = target.rsplit('@', 1)[-1].lower()
        if name in names or endpoint in targets:
            raise ValueError('Duplicate host name or SSH endpoint')
        names.add(name)
        targets.add(endpoint)
        if enabled:
            hosts.append(Host(name, target, slot, identity))
    if not hosts:
        raise ValueError('No enabled hosts')
    return Config(tuple(hosts), workers, interval, timeout)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class Scheduler:
    """One job per host per cycle. Failures never replace a successful baseline."""

    def __init__(self, config: Config, collector=collect, store=None):
        self.config = config
        self.collector = collector
        self.store = store
        self.baselines: dict[str, Snapshot] = {}
        self.last_success: dict[str, str] = {}
        self.paused: set[str] = set()
        if self.store is not None:
            for host in config.hosts:
                snapshot, last_success, paused = self.store.load(host)
                if snapshot is not None:
                    self.baselines[host.name] = snapshot
                if last_success is not None:
                    self.last_success[host.name] = last_success
                if paused:
                    self.paused.add(host.name)

    def _job(self, host):
        with tempfile.TemporaryDirectory(prefix='arrayguard-') as directory:
            return self.collector(host=host.name, target=host.target, slot=host.slot,
                                  output=Path(directory) / 'report.zip',
                                  timeout=self.config.timeout_seconds, identity=host.identity_file)

    def cycle(self):
        results = {}
        with ThreadPoolExecutor(max_workers=self.config.max_workers) as pool:
            futures = {h.name: pool.submit(self._job, h) for h in self.config.hosts
                       if h.name not in self.paused}
            for host in self.config.hosts:
                name = host.name
                if name in self.paused:
                    results[name] = dict(host=name, status='paused', stale=True,
                                         last_success=self.last_success.get(name),
                                         error='Previous timeout; inspect remote cleanup before resuming')
                    continue
                current = None
                try:
                    current = futures[name].result()
                    if current.host != name:
                        raise ValueError('Snapshot host mismatch')
                    previous = self.baselines.get(name)
                    findings = compare(previous, current) if previous else []
                    # Publish only non-identifying assessment fields; no serials or raw reports.
                    disks = [{k: row[k] for k in ('controller', 'location', 'event', 'assessment', 'alerts')}
                             for row in findings]
                    for row, finding in zip(disks, findings):
                        row['incomplete'] = finding.get('incomplete', True)
                        row['unavailable_counters'] = sorted(k for k, v in finding.get('counters', {}).items() if v is None)
                        row['unavailable_deltas'] = sorted(k for k, v in finding.get('delta', {}).items() if v is None)
                        row['counter_decreases'] = finding.get('counter_decreases', [])
                    success_time = utc_now()
                    results[name] = dict(host=name, status='analyzed' if previous else 'baseline',
                                         stale=False, last_success=success_time,
                                         report_timestamp=current.timestamp.isoformat(),
                                         disk_count=len(current.disks), findings=disks)
                except (CollectionError, ValueError, OSError) as exc:
                    # Collector documents that a timeout can leave a remote diagnostic running.
                    if isinstance(exc, CollectionError) and 'timed out' in str(exc).lower():
                        self.paused.add(name)
                    results[name] = dict(host=name, status='error', stale=True,
                                         last_success=self.last_success.get(name), error=str(exc), paused=name in self.paused)
                    current = None
                if self.store is not None:
                    self.store.record(host, current, results[name], utc_now(), name in self.paused)
                if current is not None:
                    self.baselines[name] = current
                    self.last_success[name] = results[name]['last_success']
        return list(results.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--state', type=Path, help='Private SQLite state file; omit for in-memory mode')
    parser.add_argument('--resume-host', help='Clear a persistent timeout pause after inspecting remote cleanup')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--cycles', type=int, default=1, help='Number of collection cycles (default: 1)')
    modes.add_argument('--run', action='store_true', help='Continue until interrupted')
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        positive(args.cycles, 'cycles')
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f'arrayguard: invalid config: {exc}\n')
    store = None
    count, failed = 0, False
    try:
        if args.resume_host and args.state is None:
            raise ValueError('--resume-host requires --state')
        if args.state is not None:
            store = StateStore(args.state)
        if args.resume_host:
            host = next((h for h in config.hosts if h.name == args.resume_host), None)
            if host is None:
                raise ValueError('Unknown or disabled resume host')
            store.resume(host)
        scheduler = Scheduler(config, store=store)
        while args.run or count < args.cycles:
            results = scheduler.cycle()
            print(json.dumps({'collected_at': utc_now(), 'hosts': results}), flush=True)
            failed |= any(r['stale'] for r in results)
            count += 1
            if args.run or count < args.cycles:
                time.sleep(config.interval_seconds)
    except KeyboardInterrupt:
        return 130
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f'arrayguard: state/scheduler error: {exc}\n')
    finally:
        if store is not None:
            store.close()
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
