"""Opt-in, host-staged native ECC change hooks; no added agent tools.

The source is part of the trusted controller, not the admitted repository.
Evidence is auxiliary to the independent session reader and export guard.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections import Counter
from pathlib import Path
from typing import Any

from .v2_pilot_profile import EDIT_ONLY_PLUGIN_REMOVALS

PORT = Path(__file__).resolve().parents[1] / 'scripts/ecc_v2_port'
PLUGIN = '/tmp/r107-ecc-native'
EVENTS = '/tmp/r107-ecc-events.jsonl'
FILES = {'index.js': 'pilot_hooks/index.js', 'package.json': 'pilot_hooks/package.json', 'memory.mjs': 'memory.mjs'}


def sources() -> dict[str, str]:
    result = {}
    for name, relative in FILES.items():
        file = PORT / relative
        if file.is_symlink() or not file.is_file() or file.stat().st_size > 32768:
            raise ValueError('ecc-hook-source')
        result[name] = file.read_text(encoding='utf-8')
    return result


def identity() -> str:
    return hashlib.sha256(json.dumps(sources(), sort_keys=True).encode()).hexdigest()


def configure(cfg: str, *, native: bool = False) -> str:
    row = json.loads(cfg)
    if (row.get('plugins') != (['-opencode.tool.patch'] if native else list(EDIT_ONLY_PLUGIN_REMOVALS))
            or row.get('default_agent') != 'pipeline-edit'
            or {'action': 'plugin.use', 'resource': '*', 'effect': 'deny'} not in row.get('policies', [])):
        raise ValueError('ecc-hook-profile')
    # Exact local package only. The wildcard denial and all other policies stay.
    row['plugins'].append(PLUGIN)
    row['policies'].append({'action': 'plugin.use', 'resource': PLUGIN, 'effect': 'allow'})
    return json.dumps(row, sort_keys=True)


def stage() -> str:
    commands = ['umask 077', 'mkdir ' + shlex.quote(PLUGIN),
                'if command -v sha256sum >/dev/null 2>&1; then '
                'verify_sha256() { sha256sum -c -; }; '
                'elif command -v shasum >/dev/null 2>&1; then '
                'verify_sha256() { shasum -a 256 -c -; }; '
                'else exit 1; fi']
    for name, text in sources().items():
        dest = shlex.quote(PLUGIN + '/' + name)
        commands.append('printf %s ' + shlex.quote(text) + ' > ' + dest)
        digest = hashlib.sha256(text.encode()).hexdigest()
        commands.append('printf "%s  %s\\n" ' + digest + ' ' + dest + ' | verify_sha256 >/dev/null')
    commands.append('chmod 0500 ' + shlex.quote(PLUGIN) + '; chmod 0400 ' + shlex.quote(PLUGIN) + '/*')
    return '\n'.join(commands) + '\n'


def observe(raw: bytes) -> dict[str, Any]:
    if not raw or len(raw) > 65536:
        raise ValueError('ecc-hook-evidence-size')
    rows = [json.loads(line) for line in raw.splitlines()]
    if not rows or rows[0] != {'event': 'setup'} or len(rows) > 385:
        raise ValueError('ecc-hook-setup')
    seen: dict[str, tuple[str, str]] = {}
    calls: Counter[str] = Counter()
    for row in rows[1:]:
        if not isinstance(row, dict) or set(row) != {'event', 'tool', 'id'}:
            raise ValueError('ecc-hook-event')
        event, tool, key = row['event'], row['tool'], row['id']
        if tool not in ('read', 'edit') or not isinstance(key, str) or not re.fullmatch('[a-f0-9]{64}', key):
            raise ValueError('ecc-hook-event')
        if event == 'before' and key not in seen:
            seen[key] = (tool, 'before')
        elif event == 'memory' and tool == 'edit' and seen.get(key) == ('edit', 'before'):
            seen[key] = (tool, 'memory')
        elif event == 'after' and seen.get(key) == (tool, 'memory' if tool == 'edit' else 'before'):
            seen[key] = (tool, 'after')
            calls[tool] += 1
        else:
            raise ValueError('ecc-hook-sequence')
    if not calls['edit'] or any(state != 'after' for _, state in seen.values()):
        raise ValueError('ecc-hook-incomplete')
    return {'status': 'OBSERVED', 'source_sha256': identity(), 'calls': dict(calls),
            'memory_records': calls['edit'], 'events_sha256': hashlib.sha256(raw).hexdigest()}


def observe_native(raw: bytes) -> dict[str, Any]:
    rows = [json.loads(line) for line in raw.splitlines()]
    if not rows or rows[0] != {'event': 'setup'}:
        raise ValueError('ecc-hook-setup')
    calls: Counter[str] = Counter()
    pending: dict[str, tuple[str, str]] = {}
    incomplete = False
    advice: Counter[str] = Counter()
    mutation_events = 0
    for row in rows[1:]:
        if set(row)=={'event','kind'} and row['event']=='advice' and row['kind'] in ('console-warning','format-recommended','typecheck-recommended','doc-warning'):
            advice[row['kind']]+=1
            continue
        if set(row) != {'event', 'tool', 'id'} or row['tool'] not in ('edit', 'write') or not re.fullmatch('[a-f0-9]{64}', row['id']):
            raise ValueError('ecc-hook-event')
        event, tool, key = row['event'], row['tool'], row['id']
        mutation_events += 1
        if event == 'before' and key not in pending:
            pending[key] = (tool, 'before')
        elif event == 'memory' and pending.get(key) == (tool, 'before'):
            pending[key] = (tool, 'memory')
        elif event == 'after' and pending.get(key) == (tool, 'memory'):
            pending.pop(key)
            calls[tool] += 1
        elif event == 'failed' and pending.get(key) == (tool, 'before'):
            pending.pop(key)
        else:
            incomplete = True
    return {'status': 'OBSERVED' if calls and not pending and not incomplete else 'OBSERVED_INCOMPLETE',
            'calls': dict(calls), 'memory_records': sum(calls.values()), 'advice':dict(advice),
            'no_mutation_events': mutation_events == 0 and not pending and not incomplete,
            'events_sha256': hashlib.sha256(raw).hexdigest(), 'source_sha256': identity()}


def reconcile(observed: dict[str, Any], ledger: dict[str, Any]) -> dict[str, Any]:
    # Count correlation only. The independent reader separately matches the
    # exact tool IDs/argument hashes to the trusted gateway ledger.
    expected = Counter(tool['name'] for event in ledger['ledger'] if event['event'] == 'result' for tool in event['tools'])
    if (observed.get('status') != 'OBSERVED' or observed.get('source_sha256') != identity()
            or observed.get('calls') != dict(expected) or not expected['edit']
            or observed.get('memory_records') != expected['edit']):
        raise ValueError('ecc-hook-ledger-mismatch')
    return {**observed, 'status': 'PASS', 'scope': 'native-change-hooks-only', 'correlation': 'counts; exact calls independently reconciled'}


def verify_probe(path: Path, lock: dict[str, Any]) -> None:
    # Trusted local operator evidence, not an admission or security certificate.
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError('ecc-hook-probe-path')
    report = json.loads(path.read_text())
    if (report.get('schema') != 'r107-native-hook-probe/1' or report.get('status') != 'PASS'
            or report.get('lock') != lock['content_key'] or report.get('image') != lock['images']['agent']['image_id']
            or report.get('source_sha256') != identity() or not re.fullmatch('[a-f0-9]{24}', report.get('run', ''))):
        raise ValueError('ecc-hook-probe-identity')
    evidence = path.parent / report['run'] / 'evidence.json'
    if evidence.is_symlink() or evidence.parent.is_symlink() or not evidence.is_file() or evidence.stat().st_size > 2 * 1024**2:
        raise ValueError('ecc-hook-probe-evidence')
    raw = evidence.read_bytes()
    if hashlib.sha256(raw).hexdigest() != report.get('evidence_sha256'):
        raise ValueError('ecc-hook-probe-evidence')
    row = json.loads(raw)
    from .v2_gateway_run import verify_ledger
    verify_ledger(row['ledger'])
    proof = row['ecc_native_hooks']
    if (row.get('lock_sha256') != lock['content_key'] or row.get('image') != report['image']
            or row.get('session', {}).get('status') != 'PASS' or row.get('guard', {}).get('ok') is not True
            or row.get('guard', {}).get('changed') != ['canary.txt'] or row.get('scope') != 'SYNTHETIC'
            or proof.get('status') != 'PASS' or proof.get('scope') != 'native-change-hooks-only'
            or proof.get('calls') != {'edit': 1} or proof.get('memory_records') != 1
            or proof.get('source_sha256') != identity()):
        raise ValueError('ecc-hook-probe-evidence')
