"""Final public pilot qualification on a trusted host; never admits production."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_external_gateway import ProbeQuota
from opencode_pipeline.v2_live_cycle import STAGES, Campaign, stage_spec
from opencode_pipeline.v2_live_ecc import command_for, stage_evidence
from opencode_pipeline.v2_output_guard import validate_archive
from opencode_pipeline.v2_recovery import durable
from scripts import v2_github_live as hosted_live
from scripts import v2_install as install
from scripts import v2_qualified_runtime as qualified
from scripts.v2_live_cycle import run as live_run


def source_identity() -> dict[str, str]:
    if install.git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('release-source-dirty')
    return {'commit': install.clean_commit(), 'tree': install.git('rev-parse', 'HEAD^{tree}')}


def read_proof(path: Path, expected: object) -> dict[str, Any]:
    if (path.resolve() != path or not path.is_file()
            or not 0 < path.stat().st_size <= 1024 * 1024):
        raise ValueError('release-evidence-file')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('release-evidence-digest')
    row = json.loads(raw)
    if not isinstance(row, dict):
        raise ValueError('release-evidence-object')
    return row


def verify_stage(out: Path, cid: str, stage: str, receipt: dict[str, Any],
                 runtime_identity: dict[str, Any]) -> None:
    """Reconcile one sealed stage before reuse or final verification."""
    rid = receipt.get('run_id')
    if not isinstance(rid, str) or not re.fullmatch('[a-f0-9]{24}', rid):
        raise ValueError('release-run-id')
    row = read_proof(out / stage / rid / 'evidence.json', receipt['evidence_sha256'])
    spec = stage_spec(stage)
    session = row.get('native_session')
    if (row.get('status') != 'SYNTHETIC_NATIVE_PASS' or row.get('cycle_id') != cid
            or row.get('cycle_stage') != stage or row.get('transport_mode') != 'LIVE_SYNTHETIC'
            or row.get('pilot_only') is not True or row.get('production_ready') is not False
            or row.get('live_admission') is not False or row.get('published') is not False
            or row.get('route') != 'groq/' + spec.model
            or row.get('qualified_runtime') != runtime_identity
            or row.get('export_sha256') != receipt['export_sha256']
            or not isinstance(session, dict) or session.get('status') != 'PASS'
            or session.get('independent_reader') is not True or session.get('sessions') != 1
            or session.get('model_result_sha256') != receipt['model_result_sha256']):
        raise ValueError('release-stage-evidence')


def verify_campaign(out: Path, report: dict[str, Any], runtime_identity: dict[str, Any]) -> dict[str, Any]:
    """Reconcile trusted local receipts and evidence bytes, not a copied JSON alone."""
    cid = report.get('campaign')
    if not isinstance(cid, str) or not re.fullmatch('[a-f0-9]{24}', cid):
        raise ValueError('release-campaign-id')
    quota_dir = Path.home() / '.opencode-v2-gateway-probes'
    quota = hosted_live.campaign_quota(quota_dir) if os.getenv('GITHUB_ACTIONS') == 'true' else ProbeQuota(quota_dir)
    sealed = Campaign(quota, cid).summary()
    if (sealed['status'] != 'LIVE_STAGED_PUBLIC_CYCLE_PASS'
            or set(sealed['stages']) != set(STAGES)
            or any(report.get(k) != value for k, value in sealed.items())
            or report.get('failed_stage') is not None
            or report.get('native_ecc_stage_commands_observed') is not True
            or report.get('qualified_runtime') != runtime_identity):
        raise ValueError('release-campaign-receipts')
    commands: dict[str, Any] = {}
    calls = 0
    for stage in STAGES:
        receipt = sealed['stages'][stage]
        verify_stage(out, cid, stage, receipt, runtime_identity)
        if command_for(stage) is not None:
            commands[stage] = stage_evidence(out, stage, receipt)
        calls += receipt['calls']
    if commands != report.get('native_ecc_stage_commands') or len(commands) != 6:
        raise ValueError('release-command-evidence')
    return {'status': 'PASS', 'stages': len(STAGES), 'native_command_witnesses': len(commands),
            'local_attempts': calls, 'campaign': cid}


def deliver_public_canary(out: Path, cycle: dict[str, Any]) -> dict[str, Any]:
    """Publish only the sealed, already constrained public declarative file."""
    quota_dir = Path.home() / '.opencode-v2-gateway-probes'
    quota = hosted_live.campaign_quota(quota_dir) if os.getenv('GITHUB_ACTIONS') == 'true' else ProbeQuota(quota_dir)
    campaign = Campaign(quota, cycle['campaign'])
    raw = campaign.final_export()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != cycle['stages']['reaudit']['export_sha256']:
        raise ValueError('release-public-export-digest')
    entries = validate_archive(raw)
    if len(entries) != 1 or entries[0].name != 'canary.txt':
        raise ValueError('release-public-export-scope')
    content = entries[0].data
    if content is None:
        raise ValueError('release-public-export-scope')
    text = content.decode('ascii')
    patch = ''.join(difflib.unified_diff(stage_spec('plan').before.splitlines(keepends=True),
                                         text.splitlines(keepends=True), 'a/canary.txt', 'b/canary.txt')).encode()
    durable(out / 'canary.txt', content)
    durable(out / 'canary.patch', patch)
    return {'scope': 'public-declarative-program-not-arbitrary-code', 'export_sha256': digest,
            'file_sha256': hashlib.sha256(content).hexdigest(), 'patch_sha256': hashlib.sha256(patch).hexdigest()}


def run(out: Path, expected_tree: str, *, confirmed: bool,
        qualification: qualified.Qualification | None = None) -> dict[str, Any]:
    if (confirmed is not True or sys.platform != 'linux'
            or not re.fullmatch('[a-f0-9]{40}', expected_tree) or out.resolve() != out
            or out.exists() or out == install.ROOT or install.ROOT in out.parents):
        raise ValueError('release-preflight')
    hosted = os.getenv('GITHUB_ACTIONS') == 'true'
    reservation = hosted_live.begin() if hosted else None
    source = source_identity()
    if source['tree'] != expected_tree or (reservation is not None and
            (reservation['metadata']['tree'] != expected_tree or reservation['metadata']['commit'] != source['commit'])):
        raise ValueError('release-source-tree')
    if qualification is None:
        raise ValueError('release-qualified-resources-required')
    current = qualified.load(qualification, Docker())
    out.mkdir(mode=0o700)
    report: dict[str, Any] = {'schema': 'v2-final-public-pilot/1', 'source': source,
                             'status': 'BLOCKED', 'pilot_only': True, 'production_ready': False,
                             'qualified_runtime': current.identity,
                             'live_admission': False, 'published': False, 'gitlab_issue_qualified': False,
                             'native_delegation_qualified': False, 'tdd_cycle_qualified': False,
                             'native_ecc_commands_qualified': False, 'audit_independence_proven': False,
                             'free_proven': False, 'upstream_attempts_proven': False,
                             'cross_runner_proven': False}
    if reservation is not None:
        report['github_reservation'] = reservation
        report['quota_scope'] = 'hosted-campaign-budget-charged-to-each-reserved-utc-day-exclusive-account'
    step = 'live-cycle'
    try:
        cycle = live_run(out / 'cycle', confirmed=True, native_ecc=True, qualification=qualification)
        if cycle.get('status') != 'LIVE_STAGED_PUBLIC_CYCLE_PASS':
            raise ValueError('release-cycle-blocked')
        step = 'reconcile-evidence'
        report['cycle_verification'] = verify_campaign(out / 'cycle', cycle, current.identity)
        if reservation is not None:
            attempts = report['cycle_verification'].get('local_attempts')
            if type(attempts) is not int or not 1 <= attempts <= reservation['metadata']['budget']:
                raise ValueError('release-hosted-budget-proof')
        step = 'source-recheck'
        if (source_identity() != source or qualified.load(qualification, Docker()).identity != current.identity
                or (hosted and hosted_live.require() != reservation)):
            raise ValueError('release-source-changed')
        if hosted:
            step = 'public-export'
            report['public_canary'] = deliver_public_canary(out, cycle)
        report['status'] = 'FINAL_PUBLIC_PILOT_PASS'
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        report['failed_step'] = step
    finally:
        durable(out / 'summary.json', json.dumps(report, sort_keys=True).encode())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--expected-tree', required=True)
    parser.add_argument('--qualification-dir', required=True, type=Path)
    parser.add_argument('--qualification-sha256', required=True)
    parser.add_argument('--trusted-local-host', action='store_true')
    parser.add_argument('--confirm-isolated-free-account', action='store_true')
    args = parser.parse_args()
    try:
        report = run(args.out, args.expected_tree,
                     confirmed=args.trusted_local_host and args.confirm_isolated_free_account,
                     qualification=qualified.Qualification(args.qualification_dir, args.qualification_sha256))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError):
        print('final-public-pilot-refused', file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'FINAL_PUBLIC_PILOT_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())
