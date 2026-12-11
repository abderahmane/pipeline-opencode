"""V2-L12/V2-L13: read-only source provenance and concurrency inventory.

This does not parse an issue contract, deploy n8n, admit a job or remove a lock.
Presence of source artifacts is not proof of compatibility or authorization.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import stat
import zipfile
from pathlib import Path

MAX_SOURCE = 256 * 1024 * 1024
MAX_WORKFLOW = 16 * 1024 * 1024
ANCHORS = {
    'opencode_pipeline/lock.py': ('fcntl.flock(', 'def acquire_lock(', 'def release_lock('),
    'opencode_pipeline/agent_server.py': ('_EXECUTION =', '_EXECUTION.acquire(', '_EXECUTION.release('),
    'opencode_pipeline/config.py': ('def state_root(', 'def lock_file(', 'def heartbeat_file(',
                                    'def rate_limit_file(', 'def history_file(', 'def run_state_file(', 'def log_dir('),
    'opencode_pipeline/pipeline.py': ('def _run_pipeline_locked(', 'def _autonomous_block_reason('),
    '.github/workflows/pipeline.yml': ('group: opencode-pipeline', 'cancel-in-progress:'),
    '.github/workflows/pipeline-flutter.yml': ('group: opencode-pipeline', 'cancel-in-progress:'),
}


def checked_file(path: Path, maximum: int) -> int:
    # These are operator-selected local files, never paths supplied by an issue.
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= maximum:
        raise ValueError('expected bounded regular file')
    return info.st_size


def artifact(path: Path, maximum: int, kind: str) -> dict:
    size = checked_file(path, maximum)
    h = hashlib.sha256()
    total = 0
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            total += len(chunk)
            if total > maximum:
                raise ValueError('file grew beyond limit')
            h.update(chunk)
    if total != size:
        raise ValueError('file changed during read')
    return {'kind': kind, 'size': total, 'sha256': h.hexdigest()}


def source_inputs(pa: Path | None, workflows: list[Path]) -> dict:
    """Fingerprint supplied archives only; never extract archives or emit raw JSON."""
    files = []
    if pa is not None:
        record = artifact(pa, MAX_SOURCE, 'pa-archive')
        if not zipfile.is_zipfile(pa):
            raise ValueError('PA source must be a ZIP archive')
        files.append(record)
    for path in workflows:
        record = artifact(path, MAX_WORKFLOW, 'n8n-export')
        with path.open('rb') as stream:
            raw = stream.read(MAX_WORKFLOW + 1)
        if len(raw) != record['size'] or hashlib.sha256(raw).hexdigest() != record['sha256']:
            raise ValueError('workflow changed during read')
        value = json.loads(raw)
        # An export may be a single workflow or an array of workflows.
        rows = value if isinstance(value, list) else [value]
        if not rows or not all(isinstance(x, dict) and isinstance(x.get('nodes'), list)
                               and isinstance(x.get('connections'), dict) for x in rows):
            raise ValueError('unrecognized n8n export structure')
        record['workflow_count'] = len(rows)
        record['node_count'] = sum(len(x['nodes']) for x in rows)
        files.append(record)
    if len({f['sha256'] for f in files}) != len(files):
        raise ValueError('duplicate input artifact')
    missing = ([] if pa is not None else ['PA source archive']) + ([] if workflows else ['n8n exact exports'])
    return {'artifacts': files, 'missing': missing, 'contract_verified': False,
            'state': 'blocked_missing_sources' if missing else 'manual_source_review_required'}


def inventory(repo: Path) -> list[dict]:
    findings: list[dict] = []
    for relative, anchors in ANCHORS.items():
        path = repo / relative
        try:
            checked_file(path, MAX_WORKFLOW)
            with path.open('rb') as stream:
                raw = stream.read(MAX_WORKFLOW + 1)
            if len(raw) > MAX_WORKFLOW:
                raise ValueError('source too large')
            lines = raw.decode('utf-8').splitlines()
        except (OSError, ValueError, UnicodeError):
            findings.append({'path': relative, 'state': 'unavailable'})
            continue
        findings.append({'path': relative, 'sha256': hashlib.sha256(raw).hexdigest(),
                         'anchors': {a: [i for i, line in enumerate(lines, 1) if a in line]
                                     for a in anchors}})
    return findings


def report(repo: Path, pa: Path | None = None, workflows: list[Path] | None = None) -> dict:
    return {'schema': 2, 'mode': 'read-only-preparation', 'production_ready': False,
            'v2_l12': source_inputs(pa, workflows or []),
            'v2_l13': {'state': 'blocked_until_lot12_validated', 'concurrency_enabled': False,
                      'inventory': inventory(repo),
                      'warning': 'Static anchors only; absence is not proof of independence.'}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', type=Path, required=True)
    parser.add_argument('--pa', type=Path)
    parser.add_argument('--workflow', type=Path, action='append', default=[])
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    result = report(args.repo, args.pa, args.workflow)
    with args.out.open('x', encoding='utf-8') as stream:
        json.dump(result, stream, indent=2, ensure_ascii=False)
        stream.write('\n')


if __name__ == '__main__':
    main()
