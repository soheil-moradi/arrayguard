"""Local latest-state storage, not a time-series database."""
import fcntl
import json
import os
import sqlite3
import stat
from datetime import datetime
from pathlib import Path

from .core import Disk, Snapshot


def encode(snapshot):
    return json.dumps({'host': snapshot.host, 'timestamp': snapshot.timestamp.isoformat(),
                       'disks': [dict(controller=d.controller, location=d.location,
                                      serial=d.serial, counters=d.counters)
                                 for d in snapshot.disks.values()]})


def decode(raw):
    data = json.loads(raw)
    disks = [Disk(**d) for d in data['disks']]
    return Snapshot(data['host'], datetime.fromisoformat(data['timestamp']),
                    {(d.controller, d.location): d for d in disks})


class StateStore:
    """Single scheduler owns this database; transactions replace latest state only."""

    def __init__(self, path: Path):
        path = Path(path)
        self.fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.db = None
        try:
            info = os.fstat(self.fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise ValueError('State must be a private regular file (mode 0600)')
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError('State database is already owned by another scheduler') from exc
            self.db = sqlite3.connect(path, timeout=5)
            version = self.db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise ValueError('Unsupported state schema version')
            with self.db:
                self.db.execute('''CREATE TABLE IF NOT EXISTS host_state (
                    host TEXT PRIMARY KEY, target TEXT NOT NULL, slot INTEGER NOT NULL,
                    snapshot TEXT, last_success TEXT, last_attempt TEXT NOT NULL,
                    last_result TEXT NOT NULL, successful_result TEXT,
                    paused INTEGER NOT NULL CHECK(paused IN (0,1)))''')
                self.db.execute('PRAGMA user_version=1')
        except Exception:
            self.close()
            raise

    def load(self, host):
        row = self.db.execute('''SELECT target, slot, snapshot, last_success, paused
                                 FROM host_state WHERE host=?''', (host.name,)).fetchone()
        if row is None:
            return None, None, False
        target, slot, raw, last_success, paused = row
        if (target, slot) != (host.target, host.slot):
            raise ValueError('Stored host target/slot changed; use a new alias or explicitly migrate state')
        snapshot = decode(raw) if raw is not None else None
        if snapshot is not None and snapshot.host != host.name:
            raise ValueError('Stored snapshot host mismatch')
        return snapshot, last_success, bool(paused)

    def record(self, host, snapshot, result, attempt, paused=False):
        """Failure updates freshness/attempt only; success replaces the baseline atomically."""
        raw = encode(snapshot) if snapshot is not None else None
        output = json.dumps(result)
        success = output if snapshot is not None else None
        with self.db:
            self.db.execute('''INSERT INTO host_state
                (host,target,slot,snapshot,last_success,last_attempt,last_result,successful_result,paused)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(host) DO UPDATE SET
                snapshot=COALESCE(excluded.snapshot,host_state.snapshot),
                last_success=COALESCE(excluded.last_success,host_state.last_success),
                last_attempt=excluded.last_attempt, last_result=excluded.last_result,
                successful_result=COALESCE(excluded.successful_result,host_state.successful_result),
                paused=excluded.paused''',
                (host.name, host.target, host.slot, raw, result.get('last_success'),
                 attempt, output, success, int(paused)))

    def resume(self, host):
        self.load(host)  # Reject a changed endpoint before modifying its state.
        with self.db:
            self.db.execute('UPDATE host_state SET paused=0 WHERE host=?', (host.name,))

    def close(self):
        try:
            if self.db is not None:
                self.db.close()
        finally:
            os.close(self.fd)
