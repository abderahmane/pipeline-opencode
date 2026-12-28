"""Explicit operator-only orchestration of seven public LIVE sessions."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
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
from opencode_pipeline.v2_provider_preflight import steps_for
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_role_routes import select_role_route
from scripts import v2_github_live as hosted_live
from scripts import v2_qualified_runtime as qualified

PREFLIGHT_STAGES = ('author', 'audit')
PREFLIGHT_CALLS = sum(len(steps_for(stage_spec(stage).role)) for stage in PREFLIGHT_STAGES)


def sidecar_command(out: Path, stage: str, campaign_id: str, *, hosted: bool,
                    qualification: qualified.Qualification, native_ecc: bool,
                    preflight: bool = False) -> list[str]:
    return [sys.executable, '-m', 'scripts.v2_gateway_sidecar', 'freellmapi',
            '--out', str(out), '--confirm-isolated-free-account',
            '--github-reserved' if hosted else '--trusted-local-host', '--pilot-role', stage_spec(stage).role,
            '--cycle-id', campaign_id, '--cycle-stage', stage, *qualification.arguments(),
            *(['--native-ecc'] if native_ecc else []), *(['--provider-preflight'] if preflight else [])]


def valid_preflight(row: Any, role: str, model: str) -> bool:
    """Same preflight contract for fresh and resumed local campaigns."""
    return not (not isinstance(row, dict) or row.get('schema') != 'v2-provider-preflight/1'
                or row.get('status') != 'PASS_SYNTHETIC_WIRE' or row.get('route') != 'groq/' + model
                or row.get('role') != role or row.get('synthetic') is not True
                or row.get('production_ready') is not False or row.get('live_admission') is not False
                or row.get('failed_step') is not None or row.get('client_calls') != len(steps_for(role))
                or row.get('steps') != dict.fromkeys(steps_for(role), 'PASS'))


def provider_preflights(out: Path, campaign_id: str, *, hosted: bool,
                        qualification: qualified.Qualification) -> dict[str, Any]:
    """Two distinct pinned routes before the first native session, no retries."""
    result: dict[str, Any] = {'status': 'BLOCKED', 'routes': {}, 'passed_calls': 0}
    for stage in PREFLIGHT_STAGES:
        spec = stage_spec(stage)
        folder = out / ('preflight-' + spec.role)
        result['failed_role'] = spec.role
        try:
            if hosted:
                hosted_live.require()
            child = subprocess.run(sidecar_command(folder, stage, campaign_id, hosted=hosted,
                                   qualification=qualification, native_ecc=True, preflight=True),
                                   check=False, timeout=1800)
            path = folder / 'summary.json'
            if child.returncode != 0 or not path.is_file() or not 0 < path.stat().st_size <= 65536:
                return result
            row = json.loads(path.read_bytes())
            if not valid_preflight(row, spec.role, spec.model):
                return result
            result['routes'][spec.role] = row['route']
            result['passed_calls'] += row['client_calls']
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return result
    result.update(status='PASS_SYNTHETIC_WIRE', failed_role=None)
    return result


def run(out: Path, *, confirmed: bool, native_ecc: bool = False,
        qualification: qualified.Qualification | None = None) -> dict[str, Any]:
    if (confirmed is not True or sys.platform != 'linux'
            or out.resolve() != out or out.exists()):
        raise ValueError('live-cycle-trusted-host-required')
    hosted = os.getenv('GITHUB_ACTIONS') == 'true'
    if hosted:
        hosted_live.require()
        if not native_ecc:
            raise ValueError('github-live-native-ecc-required')
    if (not os.getenv('V2_GATEWAY_ENV_FILE') or not os.getenv('V2_FREELLMAPI_ROLE_ROUTES')
            or os.getenv('V2_GATEWAY_API_KEY') or os.getenv('V2_GATEWAY_STATE_B64')):
        raise ValueError('live-cycle-bootstrap-config-required')
    # Reject a mismatched role map before any model call, not after the first stage.
    base = Route('freellmapi', os.getenv('V2_GATEWAY_PROVIDER', ''), os.getenv('V2_GATEWAY_MODEL', ''),
                 os.getenv('V2_GATEWAY_REQUEST_MODEL', ''), PORTS['freellmapi'])
    for stage in STAGES:
        spec = stage_spec(stage)
        selected = select_role_route(os.environ['V2_FREELLMAPI_ROLE_ROUTES'], spec.role, base, bootstrap=True)
        if selected.model != spec.model:
            raise ValueError('live-cycle-route')
    if not os.getenv('V2_GATEWAY_IMAGE'):
        raise ValueError('live-cycle-bootstrap-config-required')
    if qualification is None:
        raise ValueError('live-cycle-qualified-resources-required')
    current = qualified.load(qualification, Docker())
    quota_dir = Path.home() / '.opencode-v2-gateway-probes'
    quota = hosted_live.campaign_quota(quota_dir) if hosted else ProbeQuota(quota_dir)
    # A lower bound only; each actual attempt still reserves atomically.
    call_limit = hosted_live.campaign_budget() if hosted else native_call_limit(base)
    if quota.summary(base)['attempts'] + len(STAGES) + (PREFLIGHT_CALLS if native_ecc else 0) > call_limit:
        raise ValueError('live-cycle-insufficient-quota')
    out.mkdir(mode=0o700)
    campaign_id = secrets.token_hex(12)
    campaign = Campaign(quota, campaign_id)
    command_proofs: dict[str, Any] = {}
    preflight = provider_preflights(out, campaign_id, hosted=hosted, qualification=qualification) if native_ecc else None
    if preflight is not None and preflight['status'] != 'PASS_SYNTHETIC_WIRE':
        report = campaign.summary()
        report.update(status='BLOCKED', failed_stage='provider-preflight', reason='provider-preflight-blocked',
                      provider_preflight=preflight, qualified_runtime=current.identity,
                      native_ecc_stage_commands={}, native_ecc_stage_commands_observed=False)
        durable(out / 'summary.json', json.dumps(report, sort_keys=True).encode())
        return report
    return continue_stages(out, campaign, hosted=hosted, qualification=qualification,
                           native_ecc=native_ecc, runtime_identity=current.identity,
                           preflight=preflight, command_proofs=command_proofs)


def continue_stages(out: Path, campaign: Campaign, *, hosted: bool,
                    qualification: qualified.Qualification, native_ecc: bool,
                    runtime_identity: dict[str, Any], preflight: dict[str, Any] | None,
                    command_proofs: dict[str, Any], start_index: int = 0) -> dict[str, Any]:
    """Fresh campaigns start at zero; only an explicit local recovery may skip."""
    if start_index != 0 and (hosted or not 0 < start_index < len(STAGES)
                             or set(campaign.summary()['stages']) != set(STAGES[:start_index])):
        raise ValueError('live-cycle-resume-prefix')
    failed_stage: str | None = None
    reason: str | None = None
    for stage in STAGES[start_index:]:
        failed_stage = stage
        # Child is trusted controller code, not an agent. The sidecar removes
        # credentials from its environment before launching Docker processes.
        # No credentials are placed in arguments, summary or stage artifacts.
        try:
            if hosted:
                hosted_live.require()
            result = subprocess.run(sidecar_command(out / stage, stage, campaign.campaign, hosted=hosted,
                                     qualification=qualification, native_ecc=native_ecc), check=False, timeout=1800)
        except (OSError, ValueError, subprocess.SubprocessError):
            reason = 'stage-process-failed'
            break
        if result.returncode != 0:
            reason = 'stage-blocked'
            break
        # Do not accept exit zero without the independently sealed stage row.
        receipts = campaign.summary()['stages']
        if stage not in receipts:
            reason = 'stage-proof-missing'
            break
        if native_ecc and command_for(stage) is not None:
            try:
                command_proofs[stage] = stage_evidence(out, stage, receipts[stage])
            except (OSError, ValueError):
                reason = 'native-ecc-stage-proof-missing'
                break
        failed_stage = None
    report = campaign.summary()
    report['qualified_runtime'] = runtime_identity
    if native_ecc:
        report['provider_preflight'] = preflight
        report['native_ecc_stage_commands'] = command_proofs
        report['native_ecc_stage_commands_observed'] = failed_stage is None and len(command_proofs) == 6
    if failed_stage is not None:
        report.update(status='BLOCKED', failed_stage=failed_stage, reason=reason)
    else:
        report['failed_stage'] = None
    durable(out / 'summary.json', json.dumps(report, sort_keys=True).encode())
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--confirm-isolated-free-account', action='store_true')
    parser.add_argument('--trusted-local-host', action='store_true')
    parser.add_argument('--native-ecc', action='store_true')
    parser.add_argument('--qualification-dir', required=True, type=Path)
    parser.add_argument('--qualification-sha256', required=True)
    args = parser.parse_args()
    try:
        report = run(args.out, confirmed=args.confirm_isolated_free_account and args.trusted_local_host,
                     native_ecc=args.native_ecc,
                     qualification=qualified.Qualification(args.qualification_dir, args.qualification_sha256))
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        print('live-cycle-refused', file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0 if report['status'] == 'LIVE_STAGED_PUBLIC_CYCLE_PASS' else 2


if __name__ == '__main__':
    raise SystemExit(main())
