"""Authenticated handoff of public synthetic V2 ECC receipts between trusted runners.

This is not a distributed lock, a private project export, or production evidence.
The operator pins the exact source snapshot and keeps the authentication key off
artifacts. No network, credentials in receipts, or automatic retry of failures.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_acceptance_resume import read_private
from opencode_pipeline.v2_recovery import durable

MAX_BYTES = setting('v2_ext_runner_resume.max_bytes', 4 * 1024**2)
MAX_ATTEMPTS = setting('v2_ext_runner_resume.max_attempts', 256)
DOMAIN = b'OpenCode V3 synthetic runner checkpoint/1\0'
SHA = re.compile(r'[0-9a-f]{64}\Z')


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def load_key(path: Path) -> bytes:
    raw = read_private(path, 65).strip()
    if not re.fullmatch(rb'[0-9a-fA-F]{64}', raw):
        raise ValueError('V2 checkpoint key must contain 32 random bytes in hex')
    return bytes.fromhex(raw.decode('ascii'))


def clean_tree(root: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(['git', *args], cwd=root, capture_output=True, text=True,
                              check=True, timeout=20).stdout.strip()
    if git('status', '--porcelain', '--untracked-files=normal'):
        raise ValueError('V2 checkpoint requires a clean Git checkout')
    tree = git('rev-parse', 'HEAD^{tree}')
    if not re.fullmatch('[0-9a-f]{40}', tree):
        raise ValueError('V2 checkpoint engine tree')
    return tree


def identity(plans: list[dict[str, Any]], image: str, tree: str) -> dict[str, str]:
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image) or not re.fullmatch('[0-9a-f]{40}', tree):
        raise ValueError('V2 checkpoint image or tree')
    # The per-launch challenge is fresh on each host; the actual task, agent,
    # model, permissions and pinned source manifest must remain identical.
    stable = [{k: v for k, v in p.items() if k != 'marker'} for p in plans]
    return {'engine_tree': tree, 'image': image, 'plans_sha256': sha(canonical(stable))}


def seal(payload: dict[str, Any], key: bytes) -> bytes:
    if len(key) != 32:
        raise ValueError('V2 checkpoint key length')
    raw = canonical({'payload': payload, 'mac': hmac.digest(key, DOMAIN + canonical(payload), 'sha256').hex()})
    if len(raw) > MAX_BYTES:
        raise ValueError('V2 checkpoint size')
    return raw


def open_snapshot(path: Path, key: bytes, expected_sha: str) -> dict[str, Any]:
    raw = read_private(path, MAX_BYTES)
    if not SHA.fullmatch(expected_sha) or not hmac.compare_digest(sha(raw), expected_sha):
        raise ValueError('V2 checkpoint pinned digest')
    envelope = json.loads(raw)
    if not isinstance(envelope, dict) or set(envelope) != {'payload', 'mac'} or not isinstance(envelope['payload'], dict):
        raise ValueError('V2 checkpoint envelope')
    if not hmac.compare_digest(raw, seal(envelope['payload'], key)):
        raise ValueError('V2 checkpoint authentication')
    return envelope['payload']


def replace_private(path: Path, raw: bytes) -> None:
    # Single trusted writer, in a freshly-created private output directory.
    fd, name = tempfile.mkstemp(prefix='.checkpoint-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


class Journal:
    def __init__(self, path: Path, key: bytes, binding: dict[str, str], plans: list[dict[str, Any]],
                 validate: Callable[[dict[str, Any], dict[str, Any]], bool], *, source: Path | None = None,
                 expected_sha: str | None = None, retry_interrupted: bool = False):
        self.path, self.key, self.binding, self.validate = path, key, binding, validate
        self.plans = {p['case']: p for p in plans}
        if path.parent.resolve() != path.parent.absolute() or path.parent.stat().st_uid != os.getuid() or path.parent.stat().st_mode & 0o077:
            raise ValueError('V2 checkpoint output directory must be private')
        if path.exists() or path.is_symlink():
            raise ValueError('V2 checkpoint destination already exists')
        if source is None:
            if expected_sha is not None or retry_interrupted:
                raise ValueError('V2 checkpoint resume arguments')
            self.state: dict[str, Any] = {'schema': 'v3-synthetic-runner-checkpoint/1', 'identity': binding,
                                          'attempts': [], 'synthetic': True, 'production_ready': False}
        else:
            if expected_sha is None:
                raise ValueError('V2 checkpoint pinned digest required')
            self.state = open_snapshot(source, key, expected_sha)
            self.check()
            if any(a['status'] == 'BLOCKED' for a in self.state['attempts']):
                raise ValueError('V2 blocked case requires a new reviewed campaign')
            pending = self.pending()
            if bool(pending) != retry_interrupted:
                raise ValueError('V2 interrupted case requires explicit retry (only for pending case)')
            if pending:
                pending['status'] = 'INTERRUPTED'
        self.check()
        durable(path, seal(self.state, key))

    def check(self) -> None:
        row = self.state
        if (set(row) != {'schema', 'identity', 'attempts', 'synthetic', 'production_ready'}
                or row['schema'] != 'v3-synthetic-runner-checkpoint/1' or row['identity'] != self.binding
                or row['synthetic'] is not True or row['production_ready'] is not False
                or not isinstance(row['attempts'], list) or len(row['attempts']) > MAX_ATTEMPTS):
            raise ValueError('V2 checkpoint binding or schema')
        finished: set[str] = set()
        for index, entry in enumerate(row['attempts']):
            if not isinstance(entry, dict) or set(entry) != {'case', 'status', 'result', 'log_sha256'}:
                raise ValueError('V2 checkpoint attempt structure')
            case, status, result, log = (entry[k] for k in ('case', 'status', 'result', 'log_sha256'))
            if not isinstance(case, str) or case not in self.plans or case in finished:
                raise ValueError('V2 checkpoint case identity or duplicate')
            if status == 'PASS':
                if not isinstance(result, dict) or not self.validate(self.plans[case], result) or not isinstance(log, str) or not SHA.fullmatch(log):
                    raise ValueError('V2 checkpoint invalid native witness')
                finished.add(case)
            elif status in ('RUNNING', 'INTERRUPTED', 'BLOCKED'):
                if result is not None or log is not None:
                    raise ValueError('V2 checkpoint unexpected witness')
                if status in ('RUNNING', 'BLOCKED') and index != len(row['attempts']) - 1:
                    raise ValueError('V2 checkpoint unfinished attempt not last')
                if status == 'BLOCKED':
                    finished.add(case)
            else:
                raise ValueError('V2 checkpoint attempt status')

    def pending(self) -> dict[str, Any] | None:
        attempts = self.state['attempts']
        return attempts[-1] if attempts and attempts[-1]['status'] == 'RUNNING' else None

    def results(self) -> dict[str, dict[str, Any]]:
        return {a['case']: a['result'] for a in self.state['attempts'] if a['status'] == 'PASS'}

    def save(self) -> None:
        self.check()
        replace_private(self.path, seal(self.state, self.key))

    def begin(self, case: str) -> None:
        if (case not in self.plans or case in self.results() or self.pending()
                or any(a['status'] == 'BLOCKED' for a in self.state['attempts'])
                or len(self.state['attempts']) >= MAX_ATTEMPTS):
            raise ValueError('V2 checkpoint case unavailable')
        self.state['attempts'].append({'case': case, 'status': 'RUNNING', 'result': None, 'log_sha256': None})
        self.save()

    def finish(self, case: str, result: dict[str, Any], log_sha256: str | None) -> None:
        entry = self.pending()
        if entry is None or entry['case'] != case:
            raise ValueError('V2 checkpoint no matching pending case')
        if (self.validate(self.plans[case], result) and isinstance(log_sha256, str) and SHA.fullmatch(log_sha256)):
            entry.update(status='PASS', result=result, log_sha256=log_sha256)
        else:
            entry['status'] = 'BLOCKED'
        self.save()

    def digest(self) -> str:
        return sha(read_private(self.path, MAX_BYTES))
