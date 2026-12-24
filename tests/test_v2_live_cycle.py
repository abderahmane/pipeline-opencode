"""Persistent LIVE campaign contract; no provider access or Docker."""
import hashlib
import json
import sqlite3
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from opencode_pipeline.v2_ledger import digest
from opencode_pipeline.v2_live_cycle import STAGES, Campaign, stage_spec, verify_archive
from opencode_pipeline.v2_worktree_guard import pack_tree

CID = 'a' * 24


def archive(tmp_path, text):
    src = tmp_path / 'src'
    src.mkdir(exist_ok=True)
    path = src / 'canary.txt'
    path.write_text(text)
    path.chmod(0o644)
    return pack_tree(src)[0]


def route_for(stage):
    model = stage_spec(stage).model
    return Route('freellmapi', 'groq', model, model, 3001, True)


def seal(q, rid, route, role):
    q.start_native_run(rid, route, role)
    slot = q.reserve(route, native=True, run_id=rid, role=role)
    q.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200, 'usage': {'total_tokens': 4}}, native=True)
    q.seal_native_run(rid, route, role, 1)


def proof(stage):
    expected = stage_spec(stage).expected
    return {"session": {"status": "PASS", "independent_reader": True, "sessions": 1, "tools": 1,
                        "cycle_stage": stage, "model_result_sha256": digest(expected) if expected else None},
            "evidence_sha256": "a"*64}


def test_full_persistent_chain(tmp_path):
    previous = None
    for i, stage in enumerate(STAGES):
        q = ProbeQuota(tmp_path / 'quota', day=lambda: '2026-12-12')
        campaign = Campaign(q, CID)
        spec = stage_spec(stage)
        rid = f'{i:024x}'
        raw = archive(tmp_path, spec.before) if previous is None else previous
        assert campaign.claim(stage, rid, route_for(stage), raw) == raw
        seal(q, rid, route_for(stage), spec.role)
        output = archive(tmp_path, spec.after)
        row = campaign.complete(stage, rid, route_for(stage), output, **proof(stage))
        assert row['input_sha256'] == hashlib.sha256(raw).hexdigest()
        assert row['export_sha256'] == hashlib.sha256(output).hexdigest()
        previous = output
    assert campaign.final_export() == previous
    assert campaign.summary()['status'] == 'LIVE_STAGED_PUBLIC_CYCLE_PASS'
    assert q.summary(route_for('audit'))['attempts'] == len(STAGES)
    assert campaign.summary()['production_ready'] is False
    assert campaign.summary()['audit_independence_proven'] is False


def test_hosted_chain_survives_midnight_with_same_campaign_budget(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from scripts import v2_github_live as hosted

    permit = {'metadata': {'day': '2026-12-12', 'budget': 7,
                           'days': ['2026-12-12', '2026-12-13']}}
    monkeypatch.setattr(hosted, 'require', lambda: permit)
    monkeypatch.setattr(hosted, 'now', lambda: datetime(2026, 12, 12, 23, 59, tzinfo=UTC))
    previous = None
    for i, stage in enumerate(STAGES):
        if i == 3:
            monkeypatch.setattr(hosted, 'now', lambda: datetime(2026, 12, 13, 0, 1, tzinfo=UTC))
        q = hosted.campaign_quota(tmp_path / 'quota')
        campaign = Campaign(q, CID)
        spec = stage_spec(stage)
        rid = f'{i:024x}'
        raw = archive(tmp_path, spec.before) if previous is None else previous
        assert campaign.claim(stage, rid, route_for(stage), raw) == raw
        seal(q, rid, route_for(stage), spec.role)
        previous = archive(tmp_path, spec.after)
        campaign.complete(stage, rid, route_for(stage), previous, **proof(stage))
    assert campaign.final_export() == previous
    assert campaign.summary()['status'] == 'LIVE_STAGED_PUBLIC_CYCLE_PASS'
    assert q.summary(route_for('audit'))['attempts'] == 7
    with pytest.raises(ValueError, match='quota-exhausted'):
        q.reserve(route_for('audit'), native=True)


def test_refuse_order_replay_and_wrong_route(tmp_path):
    q = ProbeQuota(tmp_path / 'quota')
    c = Campaign(q, CID)
    raw = archive(tmp_path, stage_spec('plan').before)
    with pytest.raises(ValueError):
        c.claim('author', 'b'*24, route_for('author'), raw)
    with pytest.raises(ValueError):
        c.claim('plan', 'b'*24, route_for('audit'), raw)
    c.claim('plan', 'b'*24, route_for('plan'), raw)
    with pytest.raises(ValueError, match='live-cycle-export-incomplete'):
        c.final_export()
    with pytest.raises(ValueError):
        c.claim('plan', 'c'*24, route_for('plan'), raw)
    with pytest.raises(ValueError):
        c.complete('plan', 'b'*24, route_for('plan'), raw, **proof('plan'))


def test_refuse_changed_export_and_corrupted_predecessor(tmp_path):
    q = ProbeQuota(tmp_path / 'quota')
    c = Campaign(q, CID)
    raw = archive(tmp_path, stage_spec('plan').before)
    rid = 'b'*24
    c.claim('plan', rid, route_for('plan'), raw)
    seal(q, rid, route_for('plan'), 'orchestrator')
    with pytest.raises(ValueError):
        c.complete('plan', rid, route_for('plan'), archive(tmp_path, 'bad'), **proof('plan'))
    c.complete('plan', rid, route_for('plan'), raw, **proof('plan'))
    with sqlite3.connect(q.path) as db:
        db.execute("UPDATE live_cycle_stages SET export_sha256=?", ('0'*64,))
    with pytest.raises(ValueError):
        c.claim('author', 'c'*24, route_for('author'), raw)


def test_archive_exact_and_audit_prompt_does_not_supply_answer(tmp_path):
    spec = stage_spec('audit')
    assert spec.expected not in spec.prompt
    assert stage_spec('reaudit').expected not in stage_spec('reaudit').prompt
    assert verify_archive(archive(tmp_path, spec.before), spec.before)
    with pytest.raises(ValueError):
        verify_archive(archive(tmp_path, 'wrong'), spec.before)


@pytest.mark.parametrize('stage', ['plan', 'audit', 'reaudit'])
def test_read_only_stage_defers_final_answer_until_tool_result(stage):
    prompt = stage_spec(stage).prompt
    assert 'Do not answer in text before the tool returns.' in prompt
    assert 'Only after receiving the tool result' in prompt
    assert prompt.index('Do not answer in text before the tool returns.') < prompt.index('Only after receiving the tool result')


def test_live_cycle_refuses_hosted_or_fixture_before_runtime(tmp_path, monkeypatch):
    from scripts import v2_external_live as runner

    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    docker = Mock()
    monkeypatch.setattr(runner, 'Docker', docker)
    with pytest.raises(ValueError):
        runner.run(route_for('plan'), 'fake', tmp_path / 'out', confirmed=True,
                   pilot_role='orchestrator', cycle_id=CID, cycle_stage='plan')
    docker.assert_not_called()


def test_reject_missing_or_wrong_verdict_proof(tmp_path):
    q = ProbeQuota(tmp_path / 'quota')
    c = Campaign(q, CID)
    raw = archive(tmp_path, stage_spec('plan').before)
    rid = 'b'*24
    c.claim('plan', rid, route_for('plan'), raw)
    seal(q, rid, route_for('plan'), 'orchestrator')
    with pytest.raises(ValueError, match='live-cycle-reader-proof'):
        c.complete('plan', rid, route_for('plan'), raw, session={}, evidence_sha256='a'*64)
    assert c.summary()['status'] == 'BLOCKED'


@pytest.mark.parametrize('stage', ['plan', 'audit', 'reaudit'])
@pytest.mark.parametrize('bad', [False, True])
def test_native_reader_requires_expected_verdict(stage, bad):
    from opencode_pipeline.v2_direct_sessions import direct_reconcile

    spec = stage_spec(stage)
    model = {'id': spec.role, 'providerID': 'pipeline-budget'}
    session = {'id': 's', 'agent': spec.agent, 'outcome': 'succeeded', 'model': model, 'title': 'fixture'}
    args = {'path': '/work/canary.txt'}
    text = 'WRONG' if bad else spec.expected
    messages = [{'type': 'idle', 'outcome': 'succeeded'}, {'type': 'assistant', 'agent': spec.agent,
                'model': model, 'content': [{'type': 'tool', 'id': 'c', 'name': 'read', 'state': {'input': args}},
                                            {'type': 'text', 'text': text}]}]
    rows = [{'id': 'r', 'event': 'request', 'alias': spec.role},
            {'id': 'r', 'event': 'result', 'status': 'ok', 'text_sha256': digest(text), 'tools': [
                {'id': 'c', 'name': 'read', 'arguments_sha256': digest(args)}]}]
    kwargs = dict(agent=spec.agent, model=spec.role, real_prompt=spec.prompt,
                  read_only_text=spec.expected, cycle_stage=stage)
    if bad:
        with pytest.raises(ValueError, match='external-role-result'):
            direct_reconcile([session], messages, {'data': {}}, {'ledger': rows}, **kwargs)
    else:
        proof = direct_reconcile([session], messages, {'data': {}}, {'ledger': rows}, **kwargs)
        assert proof['model_result_sha256'] == digest(text)
        assert proof['cycle_stage'] == stage


def test_refuse_modified_attempt_or_verdict_after_seal(tmp_path):
    q = ProbeQuota(tmp_path / 'quota')
    c = Campaign(q, CID)
    raw = archive(tmp_path, stage_spec('plan').before)
    rid = 'b'*24
    c.claim('plan', rid, route_for('plan'), raw)
    seal(q, rid, route_for('plan'), 'orchestrator')
    c.complete('plan', rid, route_for('plan'), raw, **proof('plan'))
    with sqlite3.connect(q.path) as db:
        db.execute("UPDATE live_cycle_stages SET model_result_sha256=?", ('0'*64,))
    with pytest.raises(ValueError, match='live-cycle-reader-proof'):
        c.summary()
    with sqlite3.connect(q.path) as db:
        db.execute("UPDATE live_cycle_stages SET model_result_sha256=?", (digest(stage_spec('plan').expected),))
        db.execute("UPDATE attempts SET status='PENDING' WHERE run_id=?", (rid,))
    with pytest.raises(ValueError, match='live-cycle-run-proof'):
        c.summary()


def configure_env(monkeypatch, tmp_path):
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.delenv('V2_GATEWAY_API_KEY', raising=False)
    monkeypatch.delenv('V2_GATEWAY_STATE_B64', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('V2_GATEWAY_ENV_FILE', 'fake-not-a-real-credential')
    monkeypatch.setenv('V2_GATEWAY_IMAGE', 'fixture')
    monkeypatch.setenv('V2_GATEWAY_PROVIDER', 'groq')
    monkeypatch.setenv('V2_GATEWAY_MODEL', 'openai/gpt-oss-20b')
    monkeypatch.setenv('V2_GATEWAY_REQUEST_MODEL', 'openai/gpt-oss-20b')
    mapping = {role: {'gateway': 'freellmapi', 'provider': 'groq', 'model': model}
               for role, model in [('developer', 'openai/gpt-oss-20b'), ('orchestrator', 'openai/gpt-oss-20b'),
                                   ('auditor', 'openai/gpt-oss-120b')]}
    monkeypatch.setenv('V2_FREELLMAPI_ROLE_ROUTES', json.dumps(mapping))


def test_runner_zero_exit_without_proof_stops(tmp_path, monkeypatch):
    from scripts import v2_live_cycle as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    configure_env(monkeypatch, tmp_path)
    child = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(runner.subprocess, 'run', child)
    monkeypatch.setattr(runner.qualified, 'load', Mock(return_value=Mock(identity={'lock': 'fixture'})))
    monkeypatch.setattr(runner, 'Docker', Mock())
    qualification = runner.qualified.Qualification(tmp_path, 'a' * 64)
    report = runner.run(tmp_path / 'out', confirmed=True, qualification=qualification)
    assert report['status'] == 'BLOCKED'
    assert report['reason'] == 'stage-proof-missing'
    assert report['failed_stage'] == 'plan'
    assert child.call_count == 1
    assert all(arg in child.call_args.args[0] for arg in qualification.arguments())


def test_runner_requires_confirmation_and_rejects_bad_role_map(tmp_path, monkeypatch):
    from scripts import v2_live_cycle as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    configure_env(monkeypatch, tmp_path)
    child = Mock()
    monkeypatch.setattr(runner.subprocess, 'run', child)
    with pytest.raises(ValueError, match='live-cycle-trusted-host-required'):
        runner.run(tmp_path / 'out', confirmed=False)
    monkeypatch.setenv('V2_FREELLMAPI_ROLE_ROUTES', json.dumps({}))
    with pytest.raises(ValueError, match='role-route-schema'):
        runner.run(tmp_path / 'out', confirmed=True)
    child.assert_not_called()
    assert not (tmp_path / 'out').exists()


def test_runner_rejects_missing_qualification_before_child(tmp_path, monkeypatch):
    from scripts import v2_live_cycle as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    configure_env(monkeypatch, tmp_path)
    child = Mock()
    monkeypatch.setattr(runner.subprocess, 'run', child)
    with pytest.raises(ValueError, match='live-cycle-qualified-resources-required'):
        runner.run(tmp_path / 'out', confirmed=True)
    child.assert_not_called()


@pytest.mark.parametrize('failure', [None, 'developer', 'auditor', 'missing-proof', 'wrong-route'])
def test_two_provider_preflights_before_native_cycle(tmp_path, monkeypatch, failure):
    from pathlib import Path

    from opencode_pipeline.v2_provider_preflight import steps_for
    from scripts import v2_live_cycle as runner

    sent = []

    def child(args, **kwargs):
        role = args[args.index('--pilot-role') + 1]
        sent.append(role)
        assert '--provider-preflight' in args and '--native-ecc' in args
        out = Path(args[args.index('--out') + 1])
        if failure == role:
            return Mock(returncode=2)
        if failure == 'missing-proof':
            return Mock(returncode=0)
        out.mkdir()
        spec = stage_spec('author' if role == 'developer' else 'audit')
        row = {'schema': 'v2-provider-preflight/1', 'status': 'PASS_SYNTHETIC_WIRE',
               'route': 'groq/' + spec.model if failure != 'wrong-route' else 'wrong',
               'role': role, 'synthetic': True, 'production_ready': False, 'live_admission': False,
               'failed_step': None, 'client_calls': len(steps_for(role)), 'steps': dict.fromkeys(steps_for(role), 'PASS')}
        (out / 'summary.json').write_text(json.dumps(row))
        return Mock(returncode=0)

    monkeypatch.setattr(runner.subprocess, 'run', child)
    result = runner.provider_preflights(tmp_path, 'a' * 24, hosted=False,
                                        qualification=runner.qualified.Qualification(tmp_path, 'a' * 64))
    if failure is None:
        assert result['status'] == 'PASS_SYNTHETIC_WIRE' and result['passed_calls'] == 7
        assert sent == ['developer', 'auditor']
    else:
        assert result['status'] == 'BLOCKED'
        assert sent == (['developer', 'auditor'] if failure == 'auditor' else ['developer'])


def test_native_cycle_never_starts_if_provider_gate_blocks(tmp_path, monkeypatch):
    from scripts import v2_live_cycle as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    configure_env(monkeypatch, tmp_path)
    child = Mock()
    monkeypatch.setattr(runner.subprocess, 'run', child)
    monkeypatch.setattr(runner, 'provider_preflights', Mock(return_value={'status': 'BLOCKED', 'failed_role': 'auditor'}))
    monkeypatch.setattr(runner.qualified, 'load', Mock(return_value=Mock(identity={'lock': 'fixture'})))
    monkeypatch.setattr(runner, 'Docker', Mock())
    report = runner.run(tmp_path / 'out', confirmed=True, native_ecc=True,
                        qualification=runner.qualified.Qualification(tmp_path, 'a' * 64))
    assert report['status'] == 'BLOCKED' and report['failed_stage'] == 'provider-preflight'
    assert report['stages'] == {}
    child.assert_not_called()


@pytest.mark.parametrize('stage', ['author', 'implement', 'refactor', 'correct'])
def test_developer_stage_explicit_single_file_sequence(stage):
    prompt = stage_spec(stage).prompt
    assert 'First call read on /work/canary.txt' in prompt
    assert 'Then call edit on /work/canary.txt' in prompt
    assert 'do not create or edit another file' in prompt
    assert 'After a successful edit, finish' in prompt
