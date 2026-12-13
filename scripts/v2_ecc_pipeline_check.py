"""Targeted native ECC + synthetic pipeline acceptance; no provider or publication.

A PASS requires both real agent runs to have retained, independently checked
session/ledger/export evidence and native change hooks. The synthetic test
controller must report red -> amber (failed) -> green and a new local commit.
This is not full ECC delegation, an external attestation or a production grant.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_ecc_hooks import identity, verify_probe
from opencode_pipeline.v2_failure_detail import (
    safe_joint_diagnostic,
    safe_runner_failure,
)
from opencode_pipeline.v2_image_lock import load_lock, sha
from opencode_pipeline.v2_output_guard import MAX_ARCHIVE, validate_archive
from opencode_pipeline.v2_recovery import durable


def read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024**2:
        raise ValueError('ecc-pipeline-report-path')
    row = json.loads(path.read_bytes())
    if not isinstance(row, dict):
        raise ValueError('ecc-pipeline-report-shape')
    return row


def validate_joint(out: Path, lock: dict[str, Any], report: dict[str, Any]) -> list[dict[str, Any]]:
    if (report.get('status') != 'PASS' or report.get('schema') != 'r10-e2e/1'
            or report.get('scope') != 'SYNTHETIC' or report.get('native_ecc_hooks_requested') is not True
            or report.get('production_ready') is not False or report.get('promotion') is not False
            or report.get('red') != 1 or report.get('intermediate_test') != 1 or report.get('green') != 0
            or report.get('agent_exit') != 0 or report.get('fix_exit') != 0
            or report.get('autocorrection_attempts') != 1 or report.get('test_codes') != [1, 0]
            or report.get('calls') != [{'phase': 'dev', 'exit': 0}, {'phase': 'fix', 'exit': 0}]
            or any(not isinstance(report.get(k), str) or not re.fullmatch('[a-f0-9]{40}', report[k])
                   for k in ('commit_before', 'commit_after'))
            or report['commit_before'] == report['commit_after']):
        raise ValueError('ecc-pipeline-outcome')
    stages: dict[str, dict[str, Any]] = {}
    test_journals = 0
    for run in sorted(out.iterdir()):
        if not re.fullmatch('[a-f0-9]{24}', run.name):
            continue
        if run.is_symlink() or not run.is_dir():
            raise ValueError('ecc-pipeline-run-path')
        journal = read_json(run / 'run-state.json')
        if (journal.get('schema') != 'v2-run-state/1' or journal.get('run_id') != run.name
                or journal.get('state') != 'REMOVED'):
            raise ValueError('ecc-pipeline-run-terminal')
        evidence = run / 'evidence.json'
        if not evidence.exists():
            # Test-only journals have no agent checkpoint. Reject an incomplete
            # agent record rather than counting it as an executed native stage.
            if ('checkpoint_sha256' in journal or (run / 'checkpoint.json').exists()
                    or not isinstance(journal.get('evidence_sha256'), str)
                    or not re.fullmatch('[a-f0-9]{64}', journal['evidence_sha256'])):
                raise ValueError('ecc-pipeline-missing-agent-evidence')
            test_journals += 1
            continue
        row = read_json(evidence)
        checkpoint = run / 'checkpoint.json'
        cp = read_json(checkpoint)
        archive = run / 'verified-export.tar'
        evidence_sha = sha(evidence)
        if (archive.is_symlink() or not archive.is_file() or archive.stat().st_size > MAX_ARCHIVE
                or journal.get('checkpoint_sha256') != sha(checkpoint)
                or journal.get('evidence_sha256') != evidence_sha
                or cp.get('schema') != 'r10-recovery/1' or cp.get('run_id') != run.name
                or cp.get('lock_key') != lock['content_key'] or cp.get('evidence_sha256') != evidence_sha
                or cp.get('export_sha256') != sha(archive) or row.get('export_sha256') != cp['export_sha256']):
            raise ValueError('ecc-pipeline-checkpoint')
        entries = {e.name: e.data for e in validate_archive(archive.read_bytes()) if e.data is not None}
        value = entries.get('canary.txt')
        if set(entries) != {'canary.txt'} or value not in (b'amber', b'green'):
            raise ValueError('ecc-pipeline-export')
        phase, before = ('dev', b'red') if value == b'amber' else ('fix', b'amber')
        if phase in stages or cp.get('baseline', {}).get('manifest') != {'canary.txt': hashlib.sha256(before).hexdigest()}:
            raise ValueError('ecc-pipeline-transition')
        guard = row.get('guard', {})
        session = row.get('session', {})
        if (row.get('schema') != 'r10-run/1' or session.get('independent_reader') is not True
                or session.get('sessions') != 1 or session.get('tools') != 1
                or guard.get('manifest') != {'canary.txt': hashlib.sha256(value).hexdigest()}
                or guard.get('removed') != [] or guard.get('modes') != cp['baseline'].get('modes')):
            raise ValueError('ecc-pipeline-export-manifest')
        stages[phase] = {'schema': 'r107-native-hook-probe/1', 'status': 'PASS', 'exit': 0,
                         'lock': lock['content_key'], 'image': lock['images']['agent']['image_id'],
                         'source_sha256': identity(), 'run': run.name, 'evidence_sha256': evidence_sha,
                         'production_ready': False}
    if set(stages) != {'dev', 'fix'}:
        raise ValueError('ecc-pipeline-agent-count')
    if test_journals != 3:
        raise ValueError('ecc-pipeline-test-count')
    # Both stages must pass exactly the existing R10.7 local admission reader.
    for phase in ('dev', 'fix'):
        candidate = out / ('probe-' + phase + '.json')
        durable(candidate, json.dumps(stages[phase], sort_keys=True).encode())
        verify_probe(candidate, lock)
    return [stages['dev'], stages['fix']]


def runner_failures(out: Path) -> dict[str, Any]:
    """Read only the fixed host-side log files; never export raw output."""
    result: dict[str, Any] = {}
    for phase, name in (('dev', 'agent.log'), ('fix', 'fix.log')):
        path = out / name
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                continue
            lines = path.read_bytes().splitlines()
            if len(lines) != 2:
                continue
            detail = safe_runner_failure(json.loads(lines[1]))
            if detail:
                result[phase] = detail
        except (OSError, ValueError):
            continue
    return result


def check_pipeline(out: Path, lock_path: Path, seccomp: Path, scanner: Path, scanner_sha: str) -> dict[str, Any]:
    if out.exists() or out.resolve() != out:
        raise ValueError('ecc-pipeline-output-new')
    lock = load_lock(lock_path, seccomp, scanner, scanner_sha)
    from main_v2 import pilot
    previous = os.environ.get('OPENCODE_RUNTIME')
    try:
        report = pilot(out, lock_path, seccomp, scanner, scanner_sha,
                       authorize_synthetic=True, native_ecc_hooks=True)
    finally:
        if previous is None:
            os.environ.pop('OPENCODE_RUNTIME', None)
        else:
            os.environ['OPENCODE_RUNTIME'] = previous
    result: dict[str, Any] = {'schema': 'r108-ecc-pipeline-check/1', 'status': 'FAIL',
                             'scope': 'synthetic-pipeline-native-change-hooks', 'production_ready': False,
                             'lock': lock['content_key'], 'source_sha256': identity()}
    try:
        if read_json(out / 'report.json') != report:
            raise ValueError('ecc-pipeline-report-mismatch')
        stages = validate_joint(out, lock, report)
        # Reusable R10.7 admission proof of the successful native correction;
        # the joint evidence and report are separate, not a production grant.
        report_sha = sha(out / 'report.json')
        durable(out / 'probe.json', json.dumps(stages[1], sort_keys=True).encode())
        result.update(status='PASS', stages=stages, test_codes=[1, 0],
                      commit_before=report['commit_before'], commit_after=report['commit_after'],
                      report_sha256=report_sha)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        result['error_type'] = type(exc).__name__
        result.update(safe_joint_diagnostic({
            'reason': str(exc) if isinstance(exc, ValueError) else None,
            'pilot': report, 'runner_failures': runner_failures(out),
        }))
    durable(out / 'pipeline-check.json', json.dumps(result, sort_keys=True).encode())
    return result
