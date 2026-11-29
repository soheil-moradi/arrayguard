"""One-shot HPE ADU collection via the local OpenSSH client."""
import argparse
import json
import os
import re
import shlex
import subprocess
import tempfile
import uuid
from pathlib import Path
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError
from defusedxml.common import DefusedXmlException
from .core import parse, Snapshot

SSACLI = '/opt/smartstorageadmin/ssacli/bin/ssacli'
MAX_REPORT = 64 * 1024 * 1024


class CollectionError(RuntimeError):
    pass


def remote_command(slot: int) -> str:
    if type(slot) is not int or slot < 0:
        raise ValueError('Controller slot must be a nonnegative integer')
    directory = '/tmp/arrayguard-' + uuid.uuid4().hex
    return f'''set -eu
umask 077
work={shlex.quote(directory)}
mkdir "$work"
report="$work/report.zip"
trap 'rm -f "$report"; rmdir "$work"' 0
trap 'exit 1' 1 2 15
{shlex.quote(SSACLI)} ctrl slot={slot} diag "file=$report" >&2
size=$(wc -c < "$report")
[ "$size" -gt 0 ] && [ "$size" -le {MAX_REPORT} ] || exit 1
cat "$report"
'''


def ssh_command(target: str, slot: int, identity: Path | None = None) -> list[str]:
    if not re.fullmatch(r'(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.:-]*', target):
        raise ValueError('Invalid SSH target; use user@hostname or user@IPv4')
    args = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'ConnectTimeout=10', '-o', 'ClearAllForwardings=yes',
            '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no',
            '-o', 'ControlMaster=no', '-o', 'ControlPath=none']
    if identity is not None:
        args += ['-i', str(identity), '-o', 'IdentitiesOnly=yes']
    return args + ['--', target, remote_command(slot)]


def collect(*, host: str, target: str, slot: int, output: Path,
            timeout: int = 180, identity: Path | None = None) -> Snapshot:
    """Publish a private ZIP only after successful SSH and parser validation."""
    if not host.strip() or timeout <= 0:
        raise ValueError('Host alias and positive timeout are required')
    command = ssh_command(target, slot, identity)
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise CollectionError('Output already exists; choose a new filename')
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.arrayguard-', delete=False) as tmp:
            temp_path = Path(tmp.name)
            # Avoid buffering ZIP bytes in memory. The remote command checks the size
            # before streaming; the local check is repeated before parsing.
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=tmp,
                                    stderr=subprocess.PIPE, timeout=timeout, check=False)
        if result.returncode:
            detail = result.stderr[-2000:].decode('utf-8', errors='replace').strip()
            raise CollectionError(f'SSH/diagnostic failed (exit {result.returncode}): {detail}')
        if not 0 < temp_path.stat().st_size <= MAX_REPORT:
            raise CollectionError('Empty or oversized diagnostic report')
        snapshot = parse(temp_path, host)
        # Same filesystem, atomic publication; unlike rename, link never overwrites.
        os.link(temp_path, output)
        return snapshot
    except subprocess.TimeoutExpired as exc:
        raise CollectionError(f'Collection timed out after {timeout}s; remote cleanup is not guaranteed') from exc
    except (OSError, BadZipFile, ParseError, DefusedXmlException, ValueError) as exc:
        raise CollectionError(f'Collection failed: {exc}') from exc
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True, help='Stable host alias for analysis')
    parser.add_argument('--target', required=True, help='SSH user@hostname or SSH config alias')
    parser.add_argument('--slot', required=True, type=int, help='Verified Smart Array controller slot')
    parser.add_argument('--output', required=True, type=Path, help='New private ZIP path; parent must exist')
    parser.add_argument('--timeout', type=int, default=180, help='Total SSH timeout in seconds')
    parser.add_argument('--identity-file', type=Path)
    args = parser.parse_args()
    try:
        snapshot = collect(host=args.host, target=args.target, slot=args.slot, output=args.output,
                           timeout=args.timeout, identity=args.identity_file)
    except (CollectionError, ValueError) as exc:
        parser.exit(1, f'arrayguard: {exc}\n')
    print(json.dumps({'host': snapshot.host, 'timestamp': snapshot.timestamp.isoformat(),
                      'disks': len(snapshot.disks), 'output': str(args.output)}, indent=2))


if __name__ == '__main__':
    main()
