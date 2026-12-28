"""R10 durable host-side run journal and quota specification.

A Docker tmpfs volume is not durable when unmounted. A separate keeper must
remain running until VERIFIED (or explicit retention cleanup); this module
never assumes Docker has retained data after a restart.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
import time
from pathlib import Path
from types import TracebackType
from typing import Any

from opencode_pipeline.operational_limits import setting

MIB = 1024 * 1024
STATES = {
    'CREATED': frozenset({'LOADED', 'FAILED_RETAINED', 'ABORTED', 'LOST'}),
    'LOADED': frozenset({'RUNNING', 'FAILED_RETAINED', 'ABORTED', 'LOST'}),
    'RUNNING': frozenset({'EXITED', 'FAILED_RETAINED', 'ABORTED', 'LOST'}),
    'EXITED': frozenset({'EXPORTING', 'FAILED_RETAINED', 'ABORTED', 'LOST'}),
    'EXPORTING': frozenset({'VERIFIED', 'FAILED_RETAINED', 'ABORTED', 'LOST'}),
    'VERIFIED': frozenset({'REMOVED'}),
    'ABORTED': frozenset(), 'FAILED_RETAINED': frozenset(),
    'LOST': frozenset(), 'REMOVED': frozenset(),
}


def quota_bytes(staging_size: int) -> int:
    if type(staging_size) is not int or not 0 < staging_size <= setting("v2_output_guard.max_archive", 80 * MIB):
        raise ValueError('staging-size')
    return min(2 * staging_size + setting("v2_run_state.volume_margin", 64 * MIB), setting("v2_run_state.volume_max", 256 * MIB))


def volume_args(run_id: str, staging_size: int) -> list[str]:
    if not re.fullmatch('[a-f0-9]{24}', run_id):
        raise ValueError('run-id')
    return ['volume', 'create', '--driver', 'local', '--label', f'pl2.run={run_id}',
            '--opt', 'type=tmpfs', '--opt', 'device=tmpfs', '--opt',
            f'o=size={quota_bytes(staging_size)},uid=1000,gid=1000,mode=0700,nosuid,nodev',
            f'pl2-{run_id}']


class RunJournal:
    """Single host writer, atomic replacement, fsync of data and directory."""

    def __init__(self, root: Path, run_id: str, *, resume: bool = False):
        if not re.fullmatch('[a-f0-9]{24}', run_id):
            raise ValueError('run-id')
        self.root = root
        self.path = root / 'run-state.json'
        self.run_id = run_id
        if not resume:
            root.mkdir(mode=0o700, parents=False, exist_ok=False)
        if root.resolve() != root.absolute() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
            raise ValueError('journal-directory')
        self.fd = os.open(root / 'run.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if resume:
                if self.path.is_symlink():
                    raise ValueError('journal-link')
                self.row: dict[str, Any] = json.loads(self.path.read_text())
                if self.row.get('schema') != 'v2-run-state/1' or self.row.get('run_id') != run_id or self.row.get('state') not in STATES:
                    raise ValueError('journal-identity')
            else:
                self.row = {'schema': 'v2-run-state/1', 'run_id': run_id, 'state': 'CREATED', 'history': ['CREATED'], 'created_at': time.time(), 'updated_at': time.time()}
                self._persist(self.row)
        except BaseException:
            os.close(self.fd)
            raise

    def _persist(self, row: dict[str, Any]) -> None:
        fd, name = tempfile.mkstemp(prefix='.state-', dir=self.root)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(row, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def transition(self, state: str, *, evidence_sha256: str | None = None) -> None:
        if state not in STATES[self.row['state']]:
            raise ValueError('illegal-transition')
        if state == 'VERIFIED' and (evidence_sha256 is None or not re.fullmatch('[a-f0-9]{64}', evidence_sha256)):
            raise ValueError('verified-evidence-required')
        new = {**self.row, 'state': state, 'history': [*self.row['history'], state], 'updated_at': time.time()}
        if evidence_sha256 is not None:
            new['evidence_sha256'] = evidence_sha256
        self._persist(new)
        self.row = new

    def record(self, **fields: Any) -> None:
        """Durable immutable checkpoint fields; state can only change via transition."""
        if not fields or set(fields) - {'volume', 'checkpoint_sha256'} or set(fields) & self.row.keys():
            raise ValueError('journal-checkpoint-fields')
        new = {**self.row, **fields, 'updated_at': time.time()}
        self._persist(new)
        self.row = new

    def removal_allowed(self) -> bool:
        return bool(self.row['state'] == 'VERIFIED')

    def __enter__(self) -> RunJournal:
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 traceback: TracebackType | None) -> None:
        os.close(self.fd)
