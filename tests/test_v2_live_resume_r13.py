"""Run the complete recovery controller with real SQLite and simulated child processes."""
import json
import os
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from opencode_pipeline.v2_ledger import digest
from opencode_pipeline.v2_live_cycle import STAGES, Campaign, stage_spec
from opencode_pipeline.v2_live_ecc import command_for
from opencode_pipeline.v2_provider_preflight import steps_for
from opencode_pipeline.v2_recovery import durable
from opencode_pipeline.v2_run_state import RunJournal
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_live_resume as recover

RUNTIME = {'lock': 'fixture'}


def save(path, row):
    durable(path, json.dumps(row, sort_keys=True).encode())


def archive(folder, value):
    folder.mkdir(mode=0o700, exist_ok=True)
    file = folder / 'canary.txt'
    file.write_text(value)
    file.chmod(0o644)
    return pack_tree(folder)[0]


@pytest.fixture
def harness(tmp_path, monkeypatch, request):
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, recover)
    failed_stage, fail_http = getattr(request, 'param', ('author', 429))
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.delenv('V2_GATEWAY_API_KEY', raising=False)
    monkeypatch.delenv('V2_GATEWAY_STATE_B64', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('V2_GATEWAY_ENV_FILE', 'synthetic-only')
    monkeypatch.setenv('V2_GATEWAY_IMAGE', 'synthetic-image')
    monkeypatch.setenv('V2_GATEWAY_PROVIDER', 'groq')
    monkeypatch.setenv('V2_GATEWAY_MODEL', 'openai/gpt-oss-20b')
    monkeypatch.setenv('V2_GATEWAY_REQUEST_MODEL', 'openai/gpt-oss-20b')
    mapping = {role: {'gateway': 'freellmapi', 'provider': 'groq', 'model': stage_spec(stage).model}
               for role, stage in [('developer', 'author'), ('orchestrator', 'plan'), ('auditor', 'audit')]}
    monkeypatch.setenv('V2_FREELLMAPI_ROLE_ROUTES', json.dumps(mapping))
    root = tmp_path / 'recovery'
    q = ProbeQuota(tmp_path / '.opencode-v2-gateway-probes')
    identity = {'runtime': RUNTIME, 'day': q.day()}
    monkeypatch.setattr(recover, 'context', Mock(return_value=identity))
    docker = Mock()
    docker.command.return_value = b''
    monkeypatch.setattr(recover, 'Docker', Mock(return_value=docker))
    monkeypatch.setattr(recover.cycle, 'Docker', Mock(return_value=docker))
    monkeypatch.setattr(recover.qualified, 'load', Mock(return_value=Mock(identity=RUNTIME)))
    seen = []
    ids = []

    def child(args, **kwargs):
        out = Path(args[args.index('--out') + 1])
        cid = args[args.index('--cycle-id') + 1]
        stage = args[args.index('--cycle-stage') + 1]
        spec = stage_spec(stage)
        route = Route('freellmapi', 'groq', spec.model, spec.model, 3001, True)
        out.mkdir(mode=0o700)
        if '--provider-preflight' in args:
            seen.append('preflight-' + spec.role)
            steps = steps_for(spec.role)
            for _ in steps:
                slot = q.reserve(route, native=True)
                q.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200,
                                'usage': {'total_tokens': 3}}, native=True)
            save(out / 'summary.json', {'schema': 'v2-provider-preflight/1', 'status': 'PASS_SYNTHETIC_WIRE',
                 'route': route.identity, 'role': spec.role, 'synthetic': True, 'production_ready': False,
                 'live_admission': False, 'failed_step': None, 'client_calls': len(steps),
                 'steps': dict.fromkeys(steps, 'PASS')})
            return Mock(returncode=0)
        seen.append(stage)
        rid = f'{len(seen):024x}'
        ids.append(rid)
        campaign = Campaign(q, cid)
        raw = archive(out / 'synthetic', spec.before)
        campaign.claim(stage, rid, route, raw)
        q.start_native_run(rid, route, spec.role)
        slot = q.reserve(route, native=True, run_id=rid, role=spec.role)
        fail = stage == failed_stage and seen.count(failed_stage) == 1
        q.finish(slot, {'status': 'REFUSED' if fail else 'SYNTHETIC_PASS', 'http': fail_http if fail else 200,
                        'usage': None if fail else {'total_tokens': 3}}, native=True)
        common = {'schema': 'v2-external-native-pilot/1', 'cycle_id': cid, 'cycle_stage': stage,
                  'transport_mode': 'LIVE_SYNTHETIC', 'pilot_only': True, 'production_ready': False,
                  'live_admission': False, 'published': False, 'synthetic': True,
                  'gateway': 'freellmapi', 'pilot_role': spec.role, 'route': route.identity,
                  'qualified_runtime': RUNTIME}
        if fail:
            with RunJournal(out / rid, rid) as journal:
                journal.transition('FAILED_RETAINED')
            save(out / 'summary.json', {**common, 'status': 'BLOCKED', 'failed_stage': 'native-session',
                 'upstream_http': [{'kind': 'completion', 'http_status': fail_http}],
                 'failure_detail': {'gateway': {'available': True, 'requests': 1, 'results': 1,
                                                'successful': 0, 'transport_errors': [{'reason': 'external-live-http'}]}}})
            return Mock(returncode=2)
        q.seal_native_run(rid, route, spec.role, 1)
        result = archive(out / 'export', spec.after)
        session = {'status': 'PASS', 'independent_reader': True, 'sessions': 1, 'tools': 1, 'cycle_stage': stage,
                   'model_result_sha256': digest(spec.expected) if spec.expected else None}
        if command_for(stage):
            session['ecc_command'] = {'name': command_for(stage), 'status': 'PASS',
                                      'scope': 'independent-root-user-message', 'expanded_sha256': 'f' * 64}
        proof = {**common, 'status': 'SYNTHETIC_NATIVE_PASS', 'native_session': session,
                 'export_sha256': sha256(result).hexdigest()}
        (out / rid).mkdir(mode=0o700)
        save(out / rid / 'evidence.json', proof)
        campaign.complete(stage, rid, route, result, session=session,
                          evidence_sha256=sha256((out / rid / 'evidence.json').read_bytes()).hexdigest())
        return Mock(returncode=0)

    monkeypatch.setattr(recover.cycle.subprocess, 'run', child)
    qualification = recover.qualified.Qualification(tmp_path, 'a' * 64)
    old_mask = os.umask(0o077)
    try:
        first = recover.execute(root, qualification, confirmed=True, restarting=False)
        assert first['status'] == 'BLOCKED' and first['failed_stage'] == failed_stage
        assert seen == ['preflight-developer', 'preflight-auditor', *STAGES[:STAGES.index(failed_stage) + 1]]
        yield root, qualification, q, identity, seen, ids, first, docker
    finally:
        os.umask(old_mask)


@pytest.mark.parametrize('harness', [(stage, status) for stage in STAGES for status in (429, 502, 503, 504)], indirect=True)
def test_explicit_resume_continues_without_repeating_preflight_or_plan(harness):
    root, qualification, q, _, seen, ids, first, _ = harness
    second = recover.execute(root, qualification, confirmed=True, restarting=True)
    assert second['status'] == 'LIVE_STAGED_PUBLIC_CYCLE_PASS'
    assert second['recovery_verification']['stages'] == 7
    assert second['recovery_verification']['native_command_witnesses'] == 6
    assert all(second['stages'][stage] == receipt for stage, receipt in first['stages'].items())
    stage = first['failed_stage']
    index = STAGES.index(stage)
    assert seen == ['preflight-developer', 'preflight-auditor', *STAGES[:index + 1], *STAGES[index:]]
    assert (root / 'interrupted' / ids[index] / stage / 'summary.json').is_file()
    assert q.summary(Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001, True))['attempts'] == 15
    assert second['production_ready'] is False
    with pytest.raises(ValueError):
        recover.execute(root, qualification, confirmed=True, restarting=True)


@pytest.mark.parametrize('mutation', ['host', 'stage-report', 'plan-proof', 'preflight', 'active-agent', 'active-sidecar'])
def test_resume_refuses_before_child(harness, mutation):
    root, qualification, _, identity, seen, ids, _, docker = harness
    if mutation == 'host':
        recover.context.return_value = {**identity, 'day': 'changed'}
    elif mutation == 'stage-report':
        path = root / 'cycle' / 'author' / 'summary.json'
        row = json.loads(path.read_text())
        row['upstream_http'][0]['http_status'] = 400
        path.write_text(json.dumps(row))
    elif mutation == 'plan-proof':
        (root / 'cycle' / 'plan' / ids[0] / 'evidence.json').write_text('{}')
    elif mutation == 'preflight':
        (root / 'cycle' / 'preflight-developer' / 'summary.json').write_text('{}')
    elif mutation == 'active-agent':
        docker.command.return_value = b'agent\n'
    else:
        docker.command.side_effect = [b'', b'active\n']
    with pytest.raises(ValueError):
        recover.execute(root, qualification, confirmed=True, restarting=True)
    assert seen == ['preflight-developer', 'preflight-auditor', 'plan', 'author']
    assert (root / 'cycle' / 'author' / 'summary.json').exists()


def test_hosted_never_enables_local_resume(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    root = tmp_path / 'recovery'
    with pytest.raises(ValueError, match='resume-trusted-local-host-required'):
        recover.execute(root, recover.qualified.Qualification(tmp_path, 'a' * 64), confirmed=True, restarting=False)
    assert not root.exists()


@pytest.mark.parametrize('platform_name', ['darwin', 'win32'])
def test_non_linux_resume_still_refuses(tmp_path, monkeypatch, platform_name):
    from types import SimpleNamespace

    monkeypatch.setattr(recover, 'sys', SimpleNamespace(platform=platform_name))
    docker = Mock()
    monkeypatch.setattr(recover, 'Docker', docker)
    root = tmp_path / 'recovery'
    with pytest.raises(ValueError, match='resume-trusted-local-host-required'):
        recover.execute(root, recover.qualified.Qualification(tmp_path, 'a' * 64),
                        confirmed=True, restarting=False)
    docker.assert_not_called()
    assert not root.exists()
