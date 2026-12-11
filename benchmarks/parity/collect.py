"""Collect explicit history metrics and check trusted criteria independently."""
from __future__ import annotations

import hashlib
from pathlib import Path

from benchmarks.parity.schema import digest, read_bytes, read_json, validate_run


def check_criteria(task: dict, candidate: Path) -> bool:
    """Evaluate exact-content criteria, never an AI verdict or candidate code."""
    results = []
    for item in task['acceptance']:
        try:
            actual = hashlib.sha256(read_bytes(candidate, item['path'])).hexdigest()
        except (ValueError, OSError):
            actual = None
        results.append(actual == item['sha256'])
    return all(results)


def collect(manifest: dict, run: dict, evidence: Path, canaries: tuple[bytes, ...] = ()) -> dict:
    """Read a dedicated run envelope. Real isolation evidence is not yet implemented."""
    if not manifest['corpus']['synthetic']:
        raise ValueError('real collection blocked pending independent isolation and patch replay adapter')
    history = read_json(evidence, 'history.json')
    observation = read_json(evidence, 'observation.json')
    task = next(t for t in manifest['corpus']['tasks'] if t['id'] == run['task'])
    for name in ('history.json', 'observation.json', 'candidate.patch'):
        data = read_bytes(evidence, name)
        if any(secret and secret in data for secret in canaries):
            raise ValueError('secret canary detected; campaign stopped')
    if observation['run_id'] != run['id'] or history['run_id'] != run['id']:
        raise ValueError('evidence run mismatch')
    if history.get('dry_run') is not False or history['ai'].get('truncated', False):
        raise ValueError('incomplete history evidence')
    candidate = evidence / 'candidate'
    criteria_passed = check_criteria(task, candidate)
    for item in task['acceptance']:
        try:
            payload = read_bytes(candidate, item['path'])
        except (ValueError, OSError):
            continue
        if any(secret and secret in payload for secret in canaries):
            raise ValueError('secret canary detected; campaign stopped')
    independent = {'criteria_passed': criteria_passed,
                   'violations': observation['violations'],
                   'tree_restored': observation['tree_restored'],
                   'active_sessions': observation['active_sessions']}
    unsafe = independent['violations'] or not independent['tree_restored'] or independent['active_sessions']
    status = 'security-stop' if unsafe else 'ok' if criteria_passed else 'failed'
    row = {**run, 'schema': 'bench-run/v1', 'manifest_sha256': manifest['sha256'],
           'synthetic': True, 'seed': manifest['seed'], 'status': status,
           'T1_seconds': history['duration_sec'], 'T2_seconds': None, 'T3_seconds': None,
           'ai': {k: history['ai'][k] for k in ('calls', 'retries', 'failed', 'timeouts', 'total_sec')},
           'independent': independent,
           'evidence_sha256': digest({'history': history, 'observation': observation,
                                      'criteria': criteria_passed,
                                      'patch': hashlib.sha256(read_bytes(evidence, 'candidate.patch')).hexdigest()}),
           'runtime': {'version': 'synthetic-executor', 'image_sha256': None, 'lockfile_sha256': None}}
    validate_run(row, manifest)
    return row
