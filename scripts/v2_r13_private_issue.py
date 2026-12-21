"""Explicit private-host issue qualification and separately approved draft MR.

This command never grants unattended production admission. Provider billing
and upstream attempt reconciliation require evidence outside the gateway.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_external_gateway import ProbeQuota
from opencode_pipeline.v2_real_publish import GitLab
from opencode_pipeline.v2_recovery import durable
from scripts import v2_actions as actions
from scripts import v2_install as install
from scripts import v2_qualified_runtime as qualified
from scripts import v2_r13_gitlab_candidate as candidate
from scripts import v2_r13_private_evidence as evidence
from scripts.v2_freellmapi_bootstrap import Admin


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--state-dir', required=True, type=Path)
    p.add_argument('--run-name', required=True)
    p.add_argument('--issue', required=True, type=int)
    p.add_argument('--qualification-dir', required=True, type=Path)
    p.add_argument('--qualification-sha256', required=True)
    p.add_argument('--calls', type=int, default=12)
    p.add_argument('--test-timeout', type=int, default=120)
    sub = p.add_subparsers(dest='command', required=True)
    sub.add_parser('preview')
    run = sub.add_parser('run')
    run.add_argument('--approve', required=True)
    run.add_argument('--authorize-external-processing', action='store_true', required=True)
    run.add_argument('--exclusive-gateway', action='store_true', required=True)
    run.add_argument('--confirm-free-only', action='store_true', required=True)
    sub.add_parser('review-evidence')
    sub.add_parser('preview-draft')
    publish = sub.add_parser('publish-draft')
    publish.add_argument('--approve', required=True)
    publish.add_argument('--authorize-draft-publication', action='store_true', required=True)
    return p


def envelope(proposal: dict[str, Any], name: str) -> dict[str, Any]:
    return {'status': 'REVIEW_REQUIRED', 'action': name, 'proposal': proposal,
            'approve_sha256': candidate.fingerprint(proposal), 'production_ready': False}


def invocation(receipt: dict[str, Any], spec: qualified.Qualification) -> dict[str, Any]:
    return {'schema': 'v2-private-live-invocation/1', 'transport': 'private-loopback-freellmapi',
            'receipt_sha256': candidate.fingerprint(receipt), 'qualification_sha256': spec.summary_sha256,
            'operator_free_only_confirmed': True, 'free_proven': False,
            'upstream_attempts_proven': False, 'audit_independence_proven': False,
            'live_admission': False, 'production_ready': False}


def dispatch(args: argparse.Namespace, env: dict[str, str], token: str, password: str) -> dict[str, Any]:
    if (sys.platform != 'linux' or os.getenv('GITHUB_ACTIONS') == 'true' or not token
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', args.run_name)
            or not re.fullmatch(r'[a-f0-9]{64}', args.qualification_sha256)):
        raise ValueError('private-issue-host-or-parameters')
    root = args.state_dir
    qualified.private_directory(root)
    if root == install.ROOT or install.ROOT in root.parents:
        raise ValueError('private-issue-state-inside-source')
    out = root / args.run_name
    # A single persistent ledger root per operator-owned state directory.
    if args.run_name in ('quota', 'consents') or args.issue <= 0:
        raise ValueError('private-issue-parameters')
    spec = qualified.Qualification(args.qualification_dir, args.qualification_sha256)
    qualified.load(spec, Docker())
    api = GitLab(actions.settings(env)['base'], token)
    if args.command in ('preview', 'run'):
        if out.exists() or out.is_symlink():
            raise ValueError('private-issue-output-exists')
        proposal = candidate.preview(api, env, args.issue, qualification=spec,
                                     calls=args.calls, test_timeout=args.test_timeout)
        if not proposal.get('new_tests'):
            raise ValueError('private-issue-tdd-required')
        if args.command == 'preview':
            return envelope(proposal, 'external-processing')
        pin = candidate.fingerprint(proposal)
        if (pin != args.approve or not password or not args.authorize_external_processing
                or not args.confirm_free_only or not args.exclusive_gateway):
            raise ValueError('private-issue-run-authorization')
        # Consent is one-use even on an uncertain failure. No automatic replay.
        consents = root / 'consents'
        consents.mkdir(mode=0o700, exist_ok=True)
        qualified.private_directory(consents)
        durable(consents / (pin + '.json'), candidate.encoded({'sha256': pin, 'run_name': args.run_name}))
        quota = ProbeQuota(root / 'quota')
        admin = Admin(3001)
        admin.login(password)
        result = candidate.run_private_live(api, env, args.issue, out, token=token, qualification=spec,
            admin=admin, quota=quota, approved_sha256=pin, authorized=True, confirm_free_only=True,
            exclusive_gateway=True, calls=args.calls, test_timeout=args.test_timeout)
        if result.get('status') == 'PASS':
            report = evidence.reconcile(result, quota.path)
            durable(out / 'private-local-accounting.json', candidate.encoded(report))
        durable(out / 'private-live-invocation.json', candidate.encoded(invocation(result, spec)))
        return {'status': result['status'], 'candidate_sha256': candidate.fingerprint(result),
                'production_ready': False, 'free_proven': False, 'published': False}
    qualified.private_directory(out)
    receipt = qualified.obj(out / 'gitlab-candidate.json')
    if (qualified.obj(out / 'private-live-invocation.json') != invocation(receipt, spec)
            or receipt.get('status') != 'PASS'):
        raise ValueError('private-issue-invocation-proof')
    report = evidence.reconcile(receipt, root / 'quota/gateway-quota.sqlite3')
    if qualified.obj(out / 'private-local-accounting.json') != report:
        raise ValueError('private-issue-accounting-proof')
    if args.command == 'review-evidence':
        return {**report, 'status': 'PASS', 'admission': 'NOT_ESTABLISHED'}
    proposal = candidate.preview_publication(api, env, args.issue, out, qualification=spec)
    if args.command == 'preview-draft':
        return envelope(proposal, 'create-only-draft')
    if args.command != 'publish-draft' or not args.authorize_draft_publication or args.approve != candidate.fingerprint(proposal):
        raise ValueError('private-issue-draft-authorization')
    result = candidate.publish(api, env, args.issue, out, qualification=spec, token=token,
                               authorized=True, approved_sha256=args.approve)
    publication = result.get('publication', {})
    return {'status': result['status'], 'published': result['published'], 'mr_url': publication.get('mr_url'),
            'production_ready': False, 'free_proven': False}


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    # Secrets are never accepted as CLI arguments or inherited by subprocesses.
    token = os.environ.pop('GITLAB_TOKEN', '')
    password = os.environ.pop('V2_FREELLMAPI_ADMIN_PASSWORD', '')
    try:
        result = dispatch(args, dict(os.environ), token, password)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
        print(json.dumps({'status': 'BLOCKED', 'error_type': type(exc).__name__,
                          'production_ready': False}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result['status'] in ('PASS', 'REVIEW_REQUIRED') else 2


if __name__ == '__main__':
    raise SystemExit(main())
