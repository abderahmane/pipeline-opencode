"""Explicit same-host recovery for the public LIVE canary, not GitHub runners.

Never auto-retry, publish private evidence, reuse a failed volume or admit a
real issue. An ambiguous interruption requires operator review.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_external_gateway import (
    PORTS,
    ProbeQuota,
    Route,
    native_call_limit,
)
from opencode_pipeline.v2_live_cycle import STAGES, Campaign, stage_spec
from opencode_pipeline.v2_live_ecc import command_for, stage_evidence
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_run_state import RunJournal
from scripts import v2_install as install
from scripts import v2_live_cycle as cycle
from scripts import v2_qualified_runtime as qualified
from scripts import v2_release_qualification as release

TRANSIENT = frozenset({429, 502, 503, 504})
CONFIG = ('V2_GATEWAY_ENV_FILE', 'V2_GATEWAY_IMAGE', 'V2_GATEWAY_PROVIDER', 'V2_GATEWAY_MODEL',
          'V2_GATEWAY_REQUEST_MODEL', 'V2_FREELLMAPI_ROLE_ROUTES')


def read_private(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077 or not 0 < info.st_size <= 1024 * 1024):
        raise ValueError('resume-private-file')
    row = json.loads(path.read_bytes())
    if not isinstance(row, dict):
        raise ValueError('resume-private-object')
    return row


def context(spec: qualified.Qualification, docker: Docker, quota: ProbeQuota) -> dict[str, Any]:
    if (sys.platform != 'linux' or os.getenv('GITHUB_ACTIONS') == 'true'
            or os.getenv('V2_GATEWAY_API_KEY') or os.getenv('V2_GATEWAY_STATE_B64')
            or any(not os.getenv(k) for k in CONFIG)):
        raise ValueError('resume-local-host-only')
    runtime = qualified.load(spec, docker)
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    daemon = docker.command('info', '--format', '{{.ID}}', timeout=15).decode().strip()
    if not re.fullmatch('[a-f0-9-]{36}', boot) or not daemon or len(daemon) > 128:
        raise ValueError('resume-host-identity')
    # The credential-bearing config is only hashed in a private local record,
    # never uploaded or printed. Any account/config change requires a new run.
    config_digest = hashlib.sha256(json.dumps({k: os.environ[k] for k in CONFIG},
                                             sort_keys=True).encode()).hexdigest()
    return {'schema': 'v2-local-live-resume/1', 'runtime': runtime.identity,
            'source': release.source_identity(), 'boot': boot, 'daemon': daemon,
            'day': quota.day(), 'quota_path': str(quota.path), 'config_sha256': config_digest}


def failure_receipt(row: dict[str, Any], stage: str, cid: str,
                    runtime: dict[str, Any]) -> tuple[int, int]:
    spec = stage_spec(stage)
    if (row.get('schema') != 'v2-external-native-pilot/1' or row.get('status') != 'BLOCKED'
            or row.get('cycle_id') != cid or row.get('cycle_stage') != stage
            or row.get('failed_stage') != 'native-session' or row.get('gateway') != 'freellmapi'
            or row.get('route') != 'groq/' + spec.model or row.get('pilot_role') != spec.role
            or row.get('qualified_runtime') != runtime or row.get('transport_mode') != 'LIVE_SYNTHETIC'
            or row.get('synthetic') is not True or row.get('pilot_only') is not True
            or any(row.get(k) is not False for k in ('production_ready', 'live_admission', 'published'))):
        raise ValueError('resume-failure-identity')
    detail = row.get('failure_detail')
    events = row.get('upstream_http')
    if not isinstance(detail, dict) or not isinstance(events, list):
        raise ValueError('resume-failure-evidence')
    gateway = detail.get('gateway')
    if not isinstance(gateway, dict) or gateway.get('available') is not True:
        raise ValueError('resume-gateway-evidence')
    if any(not isinstance(e, dict) or e.get('kind') not in ('catalog', 'completion') for e in events):
        raise ValueError('resume-upstream-evidence')
    completions = [e.get('http_status') for e in events if e['kind'] == 'completion']
    calls = len(completions)
    if (not completions or type(completions[-1]) is not int or completions[-1] not in TRANSIENT
            or any(e != 200 for e in completions[:-1])
            or any(e.get('http_status') != 200 for e in events if e['kind'] == 'catalog')
            or gateway.get('requests') != calls or gateway.get('results') != calls
            or gateway.get('successful') != calls - 1
            or gateway.get('transport_errors') != [{'reason': 'external-live-http'}]):
        raise ValueError('resume-transient-not-proven')
    return completions[-1], calls


def verified_prefix(out: Path, report: dict[str, Any], campaign: Campaign,
                    runtime: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    sealed = campaign.summary()
    receipts = sealed['stages']
    if (report.get('status') != 'BLOCKED' or report.get('reason') != 'stage-blocked'
            or report.get('qualified_runtime') != runtime or report.get('native_ecc_stage_commands_observed') is not False
            or sealed['status'] != 'BLOCKED' or len(receipts) >= len(STAGES)
            or any(report.get(k) != v for k, v in sealed.items())):
        raise ValueError('resume-campaign-mismatch')
    stage = STAGES[len(receipts)]
    if report.get('failed_stage') != stage:
        raise ValueError('resume-stage-mismatch')
    commands: dict[str, Any] = {}
    for verified in STAGES[:len(receipts)]:
        receipt = receipts[verified]
        release.verify_stage(out, campaign.campaign, verified, receipt, runtime)
        if command_for(verified) is not None:
            commands[verified] = stage_evidence(out, verified, receipt)
    if commands != report.get('native_ecc_stage_commands'):
        raise ValueError('resume-command-proof')
    preflight: dict[str, Any] = {'status': 'PASS_SYNTHETIC_WIRE', 'routes': {}, 'passed_calls': 0,
                                 'failed_role': None}
    for name in cycle.PREFLIGHT_STAGES:
        spec = stage_spec(name)
        row = read_private(out / ('preflight-' + spec.role) / 'summary.json')
        if not cycle.valid_preflight(row, spec.role, spec.model):
            raise ValueError('resume-preflight-proof')
        preflight['routes'][spec.role] = row['route']
        preflight['passed_calls'] += row['client_calls']
    if preflight != report.get('provider_preflight'):
        raise ValueError('resume-preflight-proof')
    return stage, preflight, commands


def require_quiescent(docker: Docker, rid: str) -> None:
    names = docker.command('ps', '--filter', 'label=pl2.run=' + rid,
                           '--format', '{{.Names}}', timeout=15).decode().splitlines()
    if any(name != 'pl2-' + rid + '-keeper' for name in names):
        raise ValueError('resume-active-agent')
    # A sidecar has a separate lifetime and name. Refuse rather than trying to
    # kill anything belonging to another operation on the same trusted host.
    if docker.command('ps', '--filter', 'name=v2-external-upstream-', '-q', timeout=15).strip():
        raise ValueError('resume-active-sidecar')


def resume(root: Path, identity: dict[str, Any], quota: ProbeQuota, docker: Docker,
           spec: qualified.Qualification) -> dict[str, Any]:
    if read_private(root / 'identity.json') != identity:
        raise ValueError('resume-identity-changed')
    out = root / 'cycle'
    qualified.private_directory(out)
    report = read_private(out / 'summary.json')
    cid = report.get('campaign')
    if not isinstance(cid, str) or not re.fullmatch('[a-f0-9]{24}', cid):
        raise ValueError('resume-campaign-id')
    campaign = Campaign(quota, cid)
    stage, preflight, commands = verified_prefix(out, report, campaign, identity['runtime'])
    failed = out / stage
    qualified.private_directory(failed)
    http, calls = failure_receipt(read_private(failed / 'summary.json'), stage, cid, identity['runtime'])
    runs = [p for p in failed.iterdir() if re.fullmatch('[a-f0-9]{24}', p.name)]
    if len(runs) != 1:
        raise ValueError('resume-failed-run-inventory')
    path = runs[0]
    qualified.private_directory(path)
    rid = path.name
    role = stage_spec(stage)
    route = Route('freellmapi', 'groq', role.model, role.model, PORTS['freellmapi'], True)
    if quota.summary(route)['attempts'] + len(STAGES) - STAGES.index(stage) > native_call_limit(route):
        raise ValueError('resume-quota-exhausted')
    history = root / 'interrupted'
    history.mkdir(mode=0o700, exist_ok=True)
    qualified.private_directory(history)
    archive = history / rid
    if archive.exists() or archive.is_symlink():
        raise ValueError('resume-archive-exists')
    with RunJournal(path, rid, resume=True) as journal:
        if journal.row['state'] != 'FAILED_RETAINED':
            raise ValueError('resume-run-not-stopped')
        require_quiescent(docker, rid)
        # Commit the abandonment before moving files. A crash between these
        # operations fails closed on the next invocation; no silent replay.
        receipt = campaign.abandon_transient(stage, rid, http=http, calls=calls)
        archive.mkdir(mode=0o700)
        durable(archive / 'receipt.json', json.dumps(receipt, sort_keys=True).encode())
        failed.rename(archive / stage)
        (out / 'summary.json').rename(archive / 'campaign-summary.json')
    return cycle.continue_stages(out, campaign, hosted=False, qualification=spec, native_ecc=True,
                                 runtime_identity=identity['runtime'], preflight=preflight,
                                 command_proofs=commands, start_index=STAGES.index(stage))


def execute(root: Path, spec: qualified.Qualification, *, confirmed: bool, restarting: bool) -> dict[str, Any]:
    if (confirmed is not True or sys.platform != 'linux' or os.getenv('GITHUB_ACTIONS') == 'true'
            or root.resolve() != root or root == install.ROOT or install.ROOT in root.parents):
        raise ValueError('resume-trusted-local-host-required')
    os.umask(0o077)
    if not restarting:
        root.mkdir(mode=0o700)
    qualified.private_directory(root)
    fd = os.open(root / 'controller.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        docker = Docker()
        quota = ProbeQuota(Path.home() / '.opencode-v2-gateway-probes')
        identity = context(spec, docker, quota)
        if restarting:
            report = resume(root, identity, quota, docker, spec)
        else:
            durable(root / 'identity.json', json.dumps(identity, sort_keys=True).encode())
            report = cycle.run(root / 'cycle', confirmed=True, native_ecc=True, qualification=spec)
        if report['status'] == 'LIVE_STAGED_PUBLIC_CYCLE_PASS':
            # The same full verifier as the public pilot is still mandatory.
            verification = release.verify_campaign(root / 'cycle', report, identity['runtime'])
            return {**report, 'recovery_verification': verification}
        return report
    finally:
        os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('start', 'resume'))
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--qualification-dir', type=Path, required=True)
    parser.add_argument('--qualification-sha256', required=True)
    parser.add_argument('--trusted-local-host', action='store_true')
    parser.add_argument('--confirm-isolated-free-account', action='store_true')
    args = parser.parse_args()
    try:
        report = execute(args.out, qualified.Qualification(args.qualification_dir, args.qualification_sha256),
                         confirmed=args.trusted_local_host and args.confirm_isolated_free_account,
                         restarting=args.mode == 'resume')
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError):
        print('local-live-resume-refused', file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'LIVE_STAGED_PUBLIC_CYCLE_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())
