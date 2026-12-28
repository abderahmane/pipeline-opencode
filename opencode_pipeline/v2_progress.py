"""Redacted host-owned progress for the explicit V2 pilot; no agent input."""
from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

PHASES = frozenset({'STARTING', 'ISSUE_ADMISSION', 'ADMISSION', 'DEVELOPMENT', 'TESTS', 'TDD_WRITE_TESTS', 'TDD_BASELINE', 'TDD_RED', 'TDD_GREEN', 'TDD_REFACTOR', 'CHARACTERIZATION_TESTS', 'ECC_COMMAND',
                    'ACCEPTANCE_RESUME', 'CORRECTION', 'RETEST', 'DESIGN_PLAN','DESIGN_REVIEW','DESIGN_REVIEW_DESIGN','DESIGN_REVIEW_REQUIREMENTS','DESIGN_REVIEW_FUNCTIONAL','DESIGN_REVIEW_SECURITY','ACCEPTANCE','REVIEW_CORRECTION','ECC_COMMIT_MESSAGE','SEMANTIC_SCOPE','COMMIT', 'ECC_REVIEW', 'ECC_SECURITY', 'AGENTSHIELD', 'BUNDLE', 'DRAFT_PUBLICATION',
                    'LOCAL_PASS', 'DRAFT_PASS', 'FAIL', 'INTERRUPTED'})
TERMINAL = frozenset({'LOCAL_PASS', 'DRAFT_PASS', 'FAIL', 'INTERRUPTED'})
ProgressCallback = Callable[[str], None]


def emit(callback: ProgressCallback | None, phase: str) -> None:
    if callback is not None:
        callback(phase)


def private_directory(root: Path) -> None:
    if root != root.resolve(strict=True):
        raise ValueError('monitor-directory-link')
    info = root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('monitor-directory-private')


class Progress:
    """Create a fresh private directory; expose only phase and timestamps.

    Nothing from prompts, model output, repository, environment or credentials
    is serialized. An unavailable optional observer cannot change a run result.
    """

    def __init__(self, root: Path, *, native_hooks_requested: bool = False):
        if root != root.resolve() or root.exists():
            raise ValueError('monitor-directory-new')
        root.mkdir(mode=0o700)
        private_directory(root)
        self.root = root
        self.ecc_mode = 'native_hooks_requested' if native_hooks_requested else 'advisory_only'
        self.started = time.time()
        self.history: list[dict[str, Any]] = []
        self._write('STARTING')

    def _write(self, phase: str) -> None:
        if phase not in PHASES or (self.history and self.history[-1]['phase'] in TERMINAL):
            raise ValueError('monitor-phase')
        private_directory(self.root)
        now = time.time()
        history = [*self.history, {'phase': phase, 'at': now}][-128:]
        row = {'schema': 'v2-pilot-progress/1', 'phase': phase, 'started': self.started,
               'updated': now, 'history': history, 'scope': 'REAL_EDIT_ONLY_PILOT',
               'ecc_mode': self.ecc_mode, 'production_ready': False}
        fd, name = tempfile.mkstemp(prefix='.progress-', dir=self.root)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(row, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.root / 'progress.json')
            self.history = history
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def __call__(self, phase: str) -> None:
        try:
            self._write(phase)
        except (OSError, ValueError):
            # Last valid snapshot remains visible, with its original timestamp.
            # Never retry a provider call or publication because of the monitor.
            pass


def snapshot(root: Path) -> dict[str, Any]:
    private_directory(root)
    fd = os.open(root / 'progress.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('monitor-file-private')
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError('monitor-file-size')
    row = json.loads(raw)
    if (not isinstance(row, dict) or row.get('schema') != 'v2-pilot-progress/1'
            or not isinstance(row.get('phase'), str) or row['phase'] not in PHASES):
        raise ValueError('monitor-schema')
    history = row.get('history')
    if not isinstance(history, list) or not 1 <= len(history) <= 128:
        raise ValueError('monitor-history')
    def timestamp(value: Any) -> float:
        if type(value) not in (float, int) or not 0 < value < 10**11:
            raise ValueError('monitor-timestamp')
        return float(value)
    clean = []
    for event in history:
        if (not isinstance(event, dict) or not isinstance(event.get('phase'), str)
                or event['phase'] not in PHASES):
            raise ValueError('monitor-event')
        clean.append({'phase': event['phase'], 'at': timestamp(event.get('at'))})
    if clean[-1]['phase'] != row['phase']:
        raise ValueError('monitor-phase-mismatch')
    return {'schema': 'v2-pilot-progress/1', 'phase': row['phase'], 'started': timestamp(row.get('started')),
            'updated': timestamp(row.get('updated')), 'history': clean, 'scope': 'REAL_EDIT_ONLY_PILOT',
            'ecc_mode': 'native_hooks_requested' if row.get('ecc_mode') == 'native_hooks_requested' else 'advisory_only',
            'production_ready': False}
