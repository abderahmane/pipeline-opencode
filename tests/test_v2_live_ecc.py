"""Native ECC staged pilot contracts, no provider or Docker."""
import hashlib
import json

import pytest

from opencode_pipeline.v2_external_roles import role_config
from opencode_pipeline.v2_live_cycle import stage_spec
from opencode_pipeline.v2_live_ecc import (
    command_for,
    command_profile,
    command_text,
    stage_evidence,
)
from opencode_pipeline.v2_pilot_profile import edit_config


def base(stage):
    role = stage_spec(stage).role
    if role == 'developer':
        return json.dumps(edit_config({'OPENCODE_RUNTIME': 'v2'}), sort_keys=True)
    return role_config(role)


@pytest.mark.parametrize('stage', ['author', 'implement', 'refactor', 'correct', 'audit', 'reaudit'])
def test_command_profile_preserves_all_permissions(stage):
    name = command_for(stage)
    cfg = command_profile(base(stage), stage, {'command': name, 'template': 'Original $ARGUMENTS'})
    parsed = json.loads(cfg)
    assert parsed.pop('commands')[name]['agent'] == stage_spec(stage).agent
    assert parsed == json.loads(base(stage))
    assert stage_spec(stage).prompt in command_text(cfg, stage)


def test_refuse_mutated_profile_and_template():
    stage = 'audit'
    cfg = command_profile(base(stage), stage, {'command': 'code-review', 'template': 'Original $ARGUMENTS'})
    row = json.loads(cfg)
    row['permissions'] = []
    with pytest.raises(ValueError):
        command_text(json.dumps(row), stage)
    for template in ('missing', '!`ls` $ARGUMENTS', '{file:secret} $ARGUMENTS'):
        with pytest.raises(ValueError):
            command_profile(base(stage), stage, {'command': 'code-review', 'template': template})
    assert command_for('plan') is None


def test_sealed_command_evidence(tmp_path):
    stage = 'audit'
    rid = 'a' * 24
    root = tmp_path / stage / rid
    root.mkdir(parents=True)
    proof = {'status': 'SYNTHETIC_NATIVE_PASS', 'transport_mode': 'LIVE_SYNTHETIC', 'pilot_only': True,
             'production_ready': False, 'live_admission': False, 'cycle_stage': stage,
             'native_session': {'status': 'PASS', 'independent_reader': True, 'sessions': 1,
                                'ecc_command': {'status': 'PASS', 'scope': 'independent-root-user-message',
                                                'expanded_sha256': 'b' * 64, 'name': 'code-review'}}}
    raw = json.dumps(proof).encode()
    path = root / 'evidence.json'
    path.write_bytes(raw)
    receipt = {'run_id': rid, 'evidence_sha256': hashlib.sha256(raw).hexdigest()}
    assert stage_evidence(tmp_path, stage, receipt)['name'] == 'code-review'
    proof['native_session']['ecc_command']['name'] = 'tdd'
    path.write_text(json.dumps(proof))
    with pytest.raises(ValueError):
        stage_evidence(tmp_path, stage, receipt)
    receipt['evidence_sha256'] = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        stage_evidence(tmp_path, stage, receipt)


@pytest.mark.parametrize('stage', ['author', 'audit'])
def test_native_launcher_registered_only_for_exact_profile(stage):
    from unittest.mock import Mock

    from opencode_pipeline.v2_direct_sessions import agent_snapshot

    spec = stage_spec(stage)
    name = command_for(stage)
    cfg = command_profile(base(stage), stage, {'command': name, 'template': 'Original $ARGUMENTS'})
    volume = Mock()
    volume.name = 'test-volume'
    volume.create.side_effect = RuntimeError('stop before docker')
    options = {'agent': spec.agent, 'model': 'pipeline-budget/' + spec.role,
               'role': 'developer' if spec.role == 'developer' else 'auditor',
               'external_readonly': spec.role != 'developer', 'external_cycle_stage': stage}
    with pytest.raises(ValueError):
        agent_snapshot(volume, 'image', 'network', cfg, spec.prompt, 'token', 1, (),
                       native_command='wrong', **options)
    volume.create.assert_not_called()
    with pytest.raises(RuntimeError, match='stop before docker'):
        agent_snapshot(volume, 'image', 'network', cfg, spec.prompt, 'token', 1, (),
                       native_command=name, **options)
    args = volume.create.call_args.args[5]
    assert 'session.command' in args[1]
    assert args[-1] == name
    assert json.loads(args[3]) == json.loads(cfg)


def test_independent_reader_refuses_mismatched_expansion_before_docker(tmp_path):
    from unittest.mock import Mock

    from opencode_pipeline.v2_direct_sessions import independent_read

    spec = stage_spec('audit')
    cfg = command_profile(base('audit'), 'audit', {'command': 'code-review', 'template': 'Original $ARGUMENTS'})
    volume = Mock()
    with pytest.raises(ValueError, match='external-cycle-reader'):
        independent_read(volume, 'image', cfg, b'', {}, tmp_path / 'scanner', 'sha', (),
                         real_prompt=spec.prompt, external_role='auditor', cycle_stage='audit',
                         expected_command_text='wrong')
    assert not volume.mock_calls


def test_campaign_stops_after_missing_command_proof(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from scripts import v2_live_cycle as runner
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, runner)

    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    monkeypatch.delenv('V2_GATEWAY_API_KEY', raising=False)
    monkeypatch.delenv('V2_GATEWAY_STATE_B64', raising=False)
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('V2_GATEWAY_ENV_FILE', 'fake')
    monkeypatch.setenv('V2_GATEWAY_IMAGE', 'fixture')
    monkeypatch.setenv('V2_GATEWAY_PROVIDER', 'groq')
    monkeypatch.setenv('V2_GATEWAY_MODEL', 'openai/gpt-oss-20b')
    monkeypatch.setenv('V2_GATEWAY_REQUEST_MODEL', 'openai/gpt-oss-20b')
    monkeypatch.setenv('V2_FREELLMAPI_ROLE_ROUTES', json.dumps({
        role: {'gateway': 'freellmapi', 'provider': 'groq', 'model': stage_spec(stage).model}
        for role, stage in [('developer', 'author'), ('orchestrator', 'plan'), ('auditor', 'audit')]}))
    campaign = Mock()
    campaign.summary.return_value = {'status': 'BLOCKED', 'stages': {'plan': {}, 'author': {}}}
    monkeypatch.setattr(runner, 'Campaign', Mock(return_value=campaign))
    monkeypatch.setattr(runner, 'provider_preflights', Mock(return_value={'status': 'PASS_SYNTHETIC_WIRE'}))
    child = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(runner.subprocess, 'run', child)
    monkeypatch.setattr(runner.qualified, 'load', Mock(return_value=Mock(identity={'lock': 'fixture'})))
    monkeypatch.setattr(runner, 'Docker', Mock())
    report = runner.run(tmp_path / 'out', confirmed=True, native_ecc=True,
                        qualification=runner.qualified.Qualification(tmp_path, 'a' * 64))
    assert report['status'] == 'BLOCKED'
    assert report['failed_stage'] == 'author'
    assert report['reason'] == 'native-ecc-stage-proof-missing'
    assert report['native_ecc_stage_commands_observed'] is False
    assert child.call_count == 2
    assert all('--native-ecc' in call.args[0] for call in child.call_args_list)
