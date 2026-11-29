import argparse
import json
from pathlib import Path
from .core import parse, compare


def main():
    p = argparse.ArgumentParser(description='Offline HPE ADU diagnostic prototype')
    p.add_argument('--host', required=True, help='Stable host alias (all reports must belong to it)')
    p.add_argument('reports', nargs='+', type=Path)
    args = p.parse_args()
    if len(args.reports) < 2:
        p.error('At least two snapshots are required')
    snapshots = sorted((parse(path, args.host) for path in args.reports), key=lambda s: s.timestamp)
    result = [{'from': a.timestamp.isoformat(), 'to': b.timestamp.isoformat(), 'disks': compare(a, b)}
              for a, b in zip(snapshots, snapshots[1:])]
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
