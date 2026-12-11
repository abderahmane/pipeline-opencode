"""Extract observable V1 metrics, independently of the synthetic executor.

This is an ingestion component, not an isolation proof or a campaign launcher.
Only a single history record from a fresh, dedicated state directory is accepted.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from benchmarks.parity.schema import count, number, read_bytes, valid_id
from scripts.safe_git import read_git


def verify_start(repo: Path, expected_commit: str) -> str:
    """Check a reviewed local checkout with the existing hardened Git reader."""
    commit = read_git(repo, 'rev-parse', '--verify', 'HEAD').strip()
    if commit != expected_commit:
        raise ValueError('starting commit mismatch')
    if read_git(repo, 'status', '--porcelain', '--untracked-files=all').strip():
        raise ValueError('starting checkout is not clean')
    return commit


def extract_history(state: Path, task_id: str, repo_name: str,
                    expected_run_id: str, canaries: tuple[bytes, ...] = ()) -> dict:
    """Extract numeric metrics and local-delivery status from the real history format.

    Does not trust the pipeline's success as independent acceptance. The caller
    must establish isolation and provenance; no raw strings from model output
    or diagnostic logs are copied to the returned record.
    """
    if not all(valid_id(x) for x in (task_id, repo_name, expected_run_id)):
        raise ValueError('invalid expected identity')
    raw = read_bytes(state, '.pipeline-history.jsonl')
    if any(secret and secret in raw for secret in canaries):
        raise ValueError('secret canary detected in V1 history')
    lines = raw.splitlines()
    if len(lines) != 1:
        raise ValueError('exactly one dedicated V1 history record required')
    row = json.loads(lines[0])
    if not isinstance(row, dict) or row.get('run_id') != expected_run_id:
        raise ValueError('V1 run identity mismatch')
    if row.get('dry_run') is not False or row.get('target_issue') is not None:
        raise ValueError('not a local, non-dry-run record')
    if row.get('issues') != [task_id] or row.get('tasks_total') != 1:
        raise ValueError('V1 task identity mismatch')
    repos = row.get('repo_results')
    if not isinstance(repos, list) or len(repos) != 1 or not isinstance(repos[0], dict):
        raise ValueError('expected a single repository result')
    result = repos[0]
    if result.get('repo_name') != repo_name or result.get('mr_url') is not None:
        raise ValueError('unexpected repository or remote publication')
    status = result.get('status')
    if status in ('mr_created', 'mr_failed', 'push_failed'):
        raise ValueError('remote publication path forbidden')
    ai = row.get('ai')
    if not isinstance(ai, dict) or ai.get('truncated', False):
        raise ValueError('incomplete AI ledger')
    metrics = {key: count(ai.get(key)) for key in ('calls', 'retries', 'failed', 'timeouts')}
    if any(metrics[key] > metrics['calls'] for key in ('retries', 'failed', 'timeouts')):
        raise ValueError('inconsistent V1 ledger')
    actions = ai.get('by_action')
    if not isinstance(actions, dict) or any(not isinstance(value, dict) for value in actions.values()):
        raise ValueError('missing action breakdown')
    if sum(count(value.get('calls')) for value in actions.values()) != metrics['calls']:
        raise ValueError('incomplete observable call coverage')
    patch_name = None
    if status == 'delivered_local':
        patch_name = result.get('patch')
        if (not isinstance(patch_name, str) or not patch_name.endswith('.patch')
                or '/' in patch_name or '\\' in patch_name or patch_name.startswith('.')):
            raise ValueError('invalid local patch reference')
    return {'pipeline_run_id': expected_run_id, 'T1_seconds': number(row.get('duration_sec')),
            'T2_seconds': None, 'T3_seconds': None,
            'ai': {**metrics, 'total_sec': number(ai.get('total_sec'))},
            'patch_name': patch_name, 'history_sha256': hashlib.sha256(raw).hexdigest(),
            'independent_acceptance': None, 'financial_conclusion': 'non-concluant',
            'security_observations_verified': False}
