"""Join real-format local-delivery artifacts to one planned V1 repetition.

This observer does not launch a process, grant permission, or produce a
bench-run/v1. The caller supplies quiescent private directories and an
independently reviewed starting checkout. Runtime isolation is unverified.
"""
from __future__ import annotations

import hashlib
from pathlib import Path

from benchmarks.parity.replay import replay
from benchmarks.parity.schema import digest, read_bytes, valid_id, validate_manifest
from benchmarks.parity.v1_evidence import extract_history
from opencode_pipeline.task_file import _parse_header


def inspect_delivery(manifest: dict, corpus_root: Path, run_id: str,
                     repo: Path, repo_name: str, data: Path, state: Path,
                     pipeline_run_id: str, canaries: tuple[bytes, ...] = ()) -> dict:
    validate_manifest(manifest, corpus_root)
    run = next((item for item in manifest['runs'] if item['id'] == run_id), None)
    if run is None or run['arm'] != 'v1':
        raise ValueError('expected a planned V1 repetition')
    paths = (repo, data, state)
    for path in paths:
        if not path.is_dir() or path.absolute() != path.resolve():
            raise ValueError('expected absolute non-symbolic directories')
    if any(a == b or a in b.parents for i, a in enumerate(paths) for j, b in enumerate(paths) if i != j):
        raise ValueError('source, data and state must be distinct non-nested directories')
    if data.stat().st_mode & 0o077 or state.stat().st_mode & 0o077:
        raise ValueError('private data and state directories required')
    task = next(t for t in manifest['corpus']['tasks'] if t['id'] == run['task'])
    task_id = Path(task['task_file']).stem
    if not valid_id(task_id):
        raise ValueError('invalid task-file stem')
    task_text = read_bytes(corpus_root, task['task_file'], 65536)
    if hashlib.sha256(task_text).hexdigest() != task['task_sha256']:
        raise ValueError('task changed after manifest verification')
    repos, _, _ = _parse_header(task_text.decode('utf-8'), None)
    if repos != [repo_name]:
        raise ValueError('task must declare the expected single repository')
    if any(secret and secret in task_text for secret in canaries):
        raise ValueError('secret canary detected in task')
    metrics = extract_history(state, task_id, repo_name, pipeline_run_id, canaries)
    patch_name = metrics['patch_name']
    if not isinstance(patch_name, str):
        raise ValueError('no local delivery patch available for replay')
    report_path = f'results/{task_id}/report.md'
    report = read_bytes(data, report_path)
    if any(secret and secret in report for secret in canaries):
        raise ValueError('secret canary detected in delivery report')
    result = replay(repo, task, data / 'results' / task_id, canaries, patch_name=patch_name)
    body = {'schema': 'bench-delivery-evidence/v1', 'manifest_sha256': manifest['sha256'],
            'repetition_id': run_id, 'metrics': metrics, 'content_replay': result,
            'delivery_report_sha256': hashlib.sha256(report).hexdigest(),
            'campaign_admissible': False}
    return {**body, 'sha256': digest(body)}
