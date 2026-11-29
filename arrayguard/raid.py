"""Read-only Smart Array status polling, independent of deep ADU collection."""
import argparse
import json
import re
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from .collector import SSACLI, CollectionError, ssh_command
from .scheduler import load_config, positive, utc_now

SECTIONS = ('controller', 'logical', 'physical')
MARKER = 'ARRAYGUARD_STATUS:'


def status_command(host):
    # Reuse the collector's target validation and secure SSH options.
    command = ssh_command(host.target, host.slot, host.identity_file)
    prefix = f'{shlex.quote(SSACLI)} ctrl slot={host.slot}'
    lines = ['set -eu', 'export LC_ALL=C']
    for section, suffix in zip(SECTIONS, ('show status', 'ld all show status', 'pd all show status')):
        lines += [f"printf '%s\\n' '{MARKER}{section}'", f'{prefix} {suffix}']
    lines.append(f"printf '%s\\n' '{MARKER}end'")
    command[-1] = '\n'.join(lines)
    return command


def parse_status(text):
    """Require complete sections; preserve unfamiliar hardware states verbatim."""
    sections = {}
    current = None
    expected = list(SECTIONS) + ['end']
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(MARKER):
            key = line[len(MARKER):]
            if not expected or key != expected.pop(0):
                raise ValueError('Unexpected status section')
            current = key
            sections[key] = []
        elif line:
            if current is None or current == 'end':
                raise ValueError('Unexpected output outside status sections')
            sections[current].append(line)
    if expected:
        raise ValueError('Incomplete status response')

    fields = {}
    keys = {'Controller Status': 'status', 'Cache Status': 'cache_status',
            'Battery/Capacitor Status': 'battery_status', 'Battery Status': 'battery_status',
            'Capacitor Status': 'battery_status'}
    for line in sections['controller']:
        key, sep, value = line.partition(':')
        if sep and key in keys:
            name = keys[key]
            if name in fields or not value.strip():
                raise ValueError('Duplicate or empty controller status')
            fields[name] = value.strip()
    if 'status' not in fields:
        raise ValueError('Controller status not found')
    fields.setdefault('cache_status', None)
    fields.setdefault('battery_status', None)

    def drives(section, keyword):
        rows, seen = [], set()
        for line in sections[section]:
            if not line.lower().startswith(keyword):
                continue
            match = re.fullmatch(rf'{keyword}\s+(\S+)\s+\((.*)\):\s*(.+)', line, re.I)
            if not match:
                raise ValueError(f'Unrecognized {keyword} status format')
            identifier, description, status = match.groups()
            if identifier in seen:
                raise ValueError(f'Duplicate {keyword} identifier')
            seen.add(identifier)
            row = {'id': identifier, 'status': status}
            if section == 'logical':
                if not identifier.isdecimal():
                    raise ValueError('Invalid logical drive identifier')
                raid = re.search(r'\bRAID\s+([\w+-]+)', description, re.I)
                row['raid_level'] = raid.group(1) if raid else None
                rebuilding = bool(re.match(r'^(recovering|rebuilding)\b', status, re.I))
                progress = re.search(r'(\d+(?:\.\d+)?)\s*%\s*complete\b', status, re.I)
                percent = float(progress.group(1)) if rebuilding and progress else None
                if percent is not None and not 0 <= percent <= 100:
                    raise ValueError('Invalid rebuild percentage')
                row.update(rebuilding=rebuilding, rebuild_percent=percent)
            rows.append(row)
        if not rows:
            raise ValueError(f'No {keyword} status rows; unsupported or empty inventory')
        return rows

    return {'controller': fields, 'logical_drives': drives('logical', 'logicaldrive'),
            'physical_drives': drives('physical', 'physicaldrive')}


def collect_status(host, timeout=30):
    try:
        result = subprocess.run(status_command(host), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=timeout, check=False)
        if result.returncode:
            raise CollectionError(f'SSH/status failed (exit {result.returncode})')
        return parse_status(result.stdout.decode('utf-8'))
    except subprocess.TimeoutExpired as exc:
        raise CollectionError('Status collection timed out') from exc
    except (OSError, ValueError) as exc:
        raise CollectionError(f'Status collection failed: {exc}') from exc


def poll(config, timeout=30, collector=collect_status):
    def job(host):
        try:
            status = collector(host, timeout)
            return dict(host=host.name, slot=host.slot, stale=False,
                        collected_at=utc_now(), **status)
        except CollectionError as exc:
            return dict(host=host.name, slot=host.slot, stale=True, error=str(exc))
    with ThreadPoolExecutor(max_workers=config.max_workers) as pool:
        return list(pool.map(job, config.hosts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--interval', type=int, default=60)
    parser.add_argument('--timeout', type=int, default=30)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--cycles', type=int, default=1)
    modes.add_argument('--run', action='store_true')
    args = parser.parse_args()
    try:
        config = load_config(args.config)
        for name in ('interval', 'timeout', 'cycles'):
            positive(getattr(args, name), name)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.exit(2, f'arrayguard: invalid config: {exc}\n')
    count, failed = 0, False
    try:
        while args.run or count < args.cycles:
            hosts = poll(config, args.timeout)
            print(json.dumps({'collected_at': utc_now(), 'hosts': hosts}), flush=True)
            failed |= any(host['stale'] for host in hosts)
            count += 1
            if args.run or count < args.cycles:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
