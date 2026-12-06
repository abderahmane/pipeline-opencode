"""Separate network-disabled reader for the direct edit-only synthetic session.

The snapshot is untrusted and normalized without extracting it on the host.
The real agent image, not a Python substitute, reads the copied session store.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import secrets
import subprocess
import tarfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .v2_docker import DockerError, WorkVolume
from .v2_ledger import digest
from .v2_output_guard import MAX_ARCHIVE, MAX_ENTRIES, MAX_FILE, MAX_TOTAL, validate_archive
from .v2_run_state import RunJournal
from .v2_session_audit import active_empty, collect_pages
from .v2_staging import scan_archive
from .v2_test_sandbox import failed

WAIT = r'''
mkdir -p /home/agent/data /home/agent/state /home/agent/config /home/agent/cache
set +e
/usr/local/bin/opencode run --standalone --agent pipeline-edit --model pipeline-budget/developer --format json -- "$2"
rc=$?
set -e
printf '%s' "$rc" > /tmp/r10-cli-exit
while [ ! -f /tmp/r10-release ]; do sleep 1; done
exit "$rc"
'''
READ_STORE = r'''set -eu
mkdir -p /home/agent/data /home/agent/state
[ ! -d /work/data ] || cp -R /work/data/. /home/agent/data/
[ ! -d /work/state ] || cp -R /work/state/. /home/agent/state/
touch /tmp/r10-reader-ready
while [ ! -f /tmp/r10-reader-release ]; do sleep 1; done
'''


def normalize_snapshot(raw: bytes, forbidden: tuple[bytes, ...]) -> bytes:
    if len(raw) > MAX_ARCHIVE or not raw or len(raw) % 512 or any(v and v in raw for v in forbidden):
        raise ValueError('snapshot-content-or-size')
    result = io.BytesIO()
    seen: set[str] = set()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as src, tarfile.open(fileobj=result, mode='w:', format=tarfile.USTAR_FORMAT) as dst:
        for m in src:
            name = m.name
            if (name in seen or len(seen) >= MAX_ENTRIES or name.split('/')[0] not in ('data', 'state')
                    or not (m.isfile() or m.isdir()) or m.linkname or m.issparse() or m.pax_headers
                    or m.size < 0 or m.size > MAX_FILE or m.mode & 0o7000):
                raise ValueError('snapshot-entry')
            seen.add(name)
            total += m.size
            if total > MAX_TOTAL:
                raise ValueError('snapshot-total')
            entry = tarfile.TarInfo(name)
            entry.mode = 0o700 if m.isdir() else 0o644
            entry.type, entry.size = m.type, m.size
            dst.addfile(entry, src.extractfile(m) if m.isfile() else None)
        if len(raw) - src.offset < 1024 or any(raw[src.offset:]):
            raise ValueError('snapshot-trailer')
    normalized = result.getvalue()
    entries = validate_archive(normalized)
    if not any(e.data is not None and e.name.startswith('data/') for e in entries):
        raise ValueError('snapshot-empty')
    return normalized


def direct_reconcile(sessions: list[dict[str, Any]], messages: list[dict[str, Any]], active: Any,
                     evidence: dict[str, Any]) -> dict[str, Any]:
    if len(sessions) != 1 or not active_empty(active):
        raise ValueError('direct-session-inventory')
    session = sessions[0]
    if ('parentID' in session or session.get('agent') != 'pipeline-edit' or session.get('outcome') != 'succeeded'
            or session.get('model') != {'id': 'developer', 'providerID': 'pipeline-budget'}
            or not messages or messages[0].get('type') != 'idle' or messages[0].get('outcome') != 'succeeded'):
        raise ValueError('direct-session-identity')
    calls: Counter[tuple[str, str, str]] = Counter()
    texts: Counter[str] = Counter()
    for row in messages:
        if row.get('type') == 'synthetic':
            raise ValueError('unexpected-subagent')
        if row.get('type') != 'assistant':
            continue
        if row.get('agent') != 'pipeline-edit' or row.get('model') != {'id': 'developer', 'providerID': 'pipeline-budget'}:
            raise ValueError('direct-assistant-identity')
        texts[digest(''.join(p['text'] for p in row['content'] if p['type'] == 'text'))] += 1
        for part in row['content']:
            if part['type'] == 'tool':
                calls[(part['id'], part['name'], digest(part['state']['input']))] += 1
    expected_calls: Counter[tuple[str, str, str]] = Counter()
    expected_texts: Counter[str] = Counter()
    for row in evidence['ledger']:
        if row['event'] == 'result':
            if row['status'] != 'ok':
                raise ValueError('direct-ledger-result')
            expected_texts[row['text_sha256']] += 1
            for tool in row['tools']:
                expected_calls[(tool['id'], tool['name'], tool['arguments_sha256'])] += 1
    if calls != expected_calls or len(calls) != 1 or sum(calls.values()) != 1 or texts - expected_texts:
        raise ValueError('direct-ledger-mismatch')
    extra = expected_texts - texts
    if extra and (sum(extra.values()) != 1 or extra[digest(session.get('title'))] != 1
                  or digest(session.get('title')) != evidence['fixture']['title_sha256']):
        raise ValueError('direct-unattributed-response')
    return {'status': 'PASS', 'sessions': 1, 'tools': sum(calls.values()), 'independent_reader': True,
            'scope': 'copied-agent-store-and-trusted-gateway-ledger', 'qualified': False}


def agent_snapshot(volume: WorkVolume, image: str, network: str, cfg: str, prompt: str, token: str,
                   timeout: int, forbidden: tuple[bytes, ...]) -> tuple[int, bytes, bytes]:
    name = volume.name + '-agent'
    launcher = 'set -eu\nIFS= read -r PIPELINE_V2_GATEWAY_TOKEN\nexport PIPELINE_V2_GATEWAY_TOKEN\nexport OPENCODE_CONFIG_CONTENT="$1"\n' + WAIT
    volume.create(name, image, 'developer', network, '/bin/sh', ['-c', launcher, 'r10-agent', cfg, prompt], stdin=True)
    docker = volume.docker
    deadline = time.monotonic() + timeout
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(docker.result, 'start', '-ai', name, data=token.encode()+b'\n', timeout=timeout, limit=8*1024**2, merge_stderr=True)
        try:
            while time.monotonic() < deadline and not pending.done():
                code, result = docker.result('exec', name, 'cat', '/tmp/r10-cli-exit', timeout=3)
                if code == 0:
                    if result != b'0':
                        raise ValueError('agent-cli-exit')
                    break
                time.sleep(.25)
            else:
                raise subprocess.TimeoutExpired('agent-snapshot', timeout)
            # Copy twice after CLI exit; no state files are read from the live host.
            first = docker.command('exec', name, '/bin/sh', '-c', 'cd /home/agent; tar -cf - data state', limit=MAX_ARCHIVE, timeout=30)
            second = docker.command('exec', name, '/bin/sh', '-c', 'cd /home/agent; tar -cf - data state', limit=MAX_ARCHIVE, timeout=30)
            first, second = normalize_snapshot(first, forbidden), normalize_snapshot(second, forbidden)
            if first != second:
                raise ValueError('snapshot-mutated')
            docker.command('exec', name, 'touch', '/tmp/r10-release')
            rc, raw = pending.result(timeout=max(1, deadline-time.monotonic()))
            if docker.stopped(name) != rc or rc:
                raise DockerError('agent-not-stopped')
            return rc, raw, first
        finally:
            docker.remove(name)


def independent_read(volume: WorkVolume, image: str, cfg: str, snapshot: bytes, evidence: dict[str, Any],
                     scanner: Path, scanner_sha: str, forbidden: tuple[bytes, ...]) -> dict[str, Any]:
    if scan_archive(snapshot, scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('snapshot-secret-scan')
    rid = secrets.token_hex(12)
    docker = volume.docker
    with RunJournal(volume.journal.root / rid, rid) as journal:
        try:
            reader = WorkVolume(docker, journal, volume.helper, volume.seccomp, snapshot)
            name = reader.name + '-reader'
            reader.create(name, image, 'reader', 'none', '/bin/sh', ['-c', READ_STORE])
            journal.transition('RUNNING')
            try:
                docker.command('start', name)
                for _ in range(40):
                    if docker.result('exec', name, 'test', '-f', '/tmp/r10-reader-ready', timeout=3)[0] == 0:
                        break
                    time.sleep(.25)
                else:
                    raise ValueError('reader-not-ready')
                total = 0
                def get(route: str) -> Any:
                    nonlocal total
                    raw = docker.command('exec', name, '/bin/sh', '-c', 'export OPENCODE_CONFIG_CONTENT="$1"; export PIPELINE_V2_GATEWAY_TOKEN=offline-reader-placeholder; exec opencode api --standalone GET "$2"', 'reader', cfg, route, limit=8*1024**2, timeout=15)
                    total += len(raw)
                    if total > 8*1024**2 or any(v and v in raw for v in forbidden):
                        raise ValueError('reader-output-limit-or-token')
                    return json.loads(raw)
                def pages(route: str) -> list[dict[str, Any]]:
                    return collect_pages(lambda cursor: get(route+'?'+urlencode({'limit':20, **({'cursor':cursor} if cursor is not None else {})})))
                sessions = pages('/api/session')
                if len(sessions) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', sessions[0]['id']):
                    raise ValueError('reader-session-id')
                route = '/api/session/' + sessions[0]['id']
                if get(route).get('data') != sessions[0]:
                    raise ValueError('reader-detail')
                report = direct_reconcile(sessions, pages(route+'/message'), get('/api/session/active'), evidence)
                docker.command('exec', name, 'touch', '/tmp/r10-reader-release')
                docker.command('wait', name, timeout=15)
                if docker.stopped(name) != 0:
                    raise ValueError('reader-exit')
            finally:
                docker.remove(name)
            journal.transition('EXITED')
            journal.transition('EXPORTING')
            journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(snapshot).hexdigest())
            reader.remove_verified()
            return report
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            failed(journal)
            raise
