"""Offline tests for the exact FreeLLMAPI administrative contract."""
import json
import sys
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_external_gateway import Route
from scripts import v2_freellmapi_bootstrap as boot
from scripts import v2_gateway_sidecar as sidecar

ROUTE = Route('freellmapi', 'groq', boot.MODEL, boot.MODEL, 3001)
RAW = ('ENCRYPTION_KEY=' + 'a' * 64 + '\nFREEAPI_CONFIG_JSON=' + json.dumps({
    'keys': [{'platform': 'groq', 'key': 'gsk_' + 'b' * 40, 'label': 'opencode-test'}],
}) + '\nFREELLMAPI_UPDATE_CHECK=off')


def test_prepare():
    raw, password = boot.prepare(RAW, ROUTE, boot.IMAGE)
    config = dict(line.split('=', 1) for line in raw.splitlines())
    spec = json.loads(config['FREEAPI_CONFIG_JSON'])
    assert spec['admin'] == {'email': boot.EMAIL, 'password': password}
    assert spec['keys'] == json.loads(RAW.splitlines()[1].split('=', 1)[1])['keys']
    assert config['CATALOG_SYNC_DISABLED'] == '1'
    assert config['MODEL_PROBE_ENABLED'] == '0'
    assert config['COOLDOWN_PROBE_DISABLED'] == '1'
    assert len(password) == 64
    assert boot.prepare(RAW, ROUTE, boot.IMAGE)[1] != password


@pytest.mark.parametrize('raw', [RAW + '\nPORT=1', RAW + '\nENCRYPTION_KEY=bad', RAW.replace('groq', 'openai'),
                                RAW.replace('gsk_', 'wrong_'), RAW.replace('off', 'on'),
                                RAW.replace('"keys":', '"keys":[],"keys":'),
                                RAW.replace('"label":', '"extra":true,"label":'), ''])
def test_bad_config(raw):
    with pytest.raises(ValueError):
        boot.prepare(raw, ROUTE, boot.IMAGE)


def test_reject_unreviewed_image_and_route():
    with pytest.raises(ValueError):
        boot.prepare(RAW, ROUTE, boot.IMAGE[:-1] + '0')
    with pytest.raises(ValueError):
        boot.prepare(RAW, Route('freellmapi', 'groq', 'other', 'other', 3001), boot.IMAGE)


def row(id=1, **kwargs):
    return {'id': id, 'platform': 'groq', 'enabled': True, 'keyless': False} | kwargs


def admin_mock(initial, final, guards=None, unify=None, key=None, models=None):
    admin = Mock(spec=boot.Admin)
    def call(method, path, body=None):
        if path == '/api/keys':
            return initial if sum(c.args[:2] == ('GET', '/api/keys') for c in admin.call.call_args_list) == 1 else final
        if method in {'PATCH', 'PUT'}:
            return {'success': True}
        if path == '/api/settings/guardrails':
            return boot.GUARDRAILS if guards is None else guards
        if path == '/api/settings/unify':
            return {'enabled': True, 'overrides': boot.EMPTY_OVERRIDES} if unify is None else unify
        if path == '/api/models':
            return [{'platform': 'groq', 'modelId': boot.MODEL, 'enabled': True,
                     'supportsTools': True, 'hasProvider': True, 'keyCount': 1,
                     'keyId': None}] if models is None else models
        if path == '/api/settings/api-key':
            return {'apiKey': 'freellmapi-' + 'c' * 48 if key is None else key}
        raise AssertionError(path)
    admin.call.side_effect = call
    return admin


def test_configure_and_readback():
    anonymous = row(2, platform='other', keyless=True)
    admin = admin_mock([row(), anonymous], [row(**boot.CAPS), anonymous | {'enabled': False}])
    assert boot.configure(admin) == 'freellmapi-' + 'c' * 48
    admin.call.assert_any_call('PATCH', '/api/keys/2', {'enabled': False})
    admin.call.assert_any_call('PATCH', '/api/keys/1', boot.CAPS)
    assert all('/v1/' not in c.args[1] for c in admin.call.call_args_list)


@pytest.mark.parametrize('initial,final', [([], []), ([row(), row(2)], []),
    ([row(platform='other')], []), ([row(id='1')], []), ([row()], [row()]),
    ([row()], [row(**boot.CAPS), row(2, platform='other', keyless=True)]),
    ([row()], [row(**boot.CAPS) | {'monthlyRequestCap': 0}])])
def test_refuses_bad_route(initial, final):
    admin = admin_mock(initial, final)
    with pytest.raises(ValueError):
        boot.configure(admin)
    assert not any(c.args[1] == '/api/settings/api-key' for c in admin.call.call_args_list)


@pytest.mark.parametrize('options', [{'guards': {}}, {'unify': {'enabled': False, 'overrides': boot.EMPTY_OVERRIDES}}, {'key': 'gsk_invalid'}])
def test_bad_guardrail_or_key(options):
    with pytest.raises(ValueError):
        boot.configure(admin_mock([row()], [row(**boot.CAPS)], **options))


def test_login(monkeypatch):
    admin = boot.Admin(3001)
    call = Mock(side_effect=[{'status': 'ok', 'extra': True}, {'token': 'a' * 48}])
    monkeypatch.setattr(admin, 'call', call)
    admin.login('password')
    assert admin.token == 'a' * 48
    call.assert_called_with('POST', '/api/auth/login', {'email': boot.EMAIL, 'password': 'password'})


def test_admin_http_redirect_rejected(monkeypatch):
    client = Mock()
    client.getresponse.return_value.status = 302
    connect = Mock(return_value=client)
    monkeypatch.setattr(boot.http.client, 'HTTPConnection', connect)
    admin = boot.Admin(3001)
    with pytest.raises(ValueError, match='bootstrap-admin-http'):
        admin.call('GET', '/api/keys')
    connect.assert_called_once_with('127.0.0.1', 3001, timeout=5)
    client.close.assert_called_once()


@pytest.mark.parametrize('mode', ['success', 'large-model', 'local-handoff', 'admin-failure', 'wrong-uid', 'wrong-container-user'])
def test_sidecar_bootstrap_unprivileged(monkeypatch, tmp_path, mode, capsys):
    out = tmp_path / 'report'
    for name, value in {
        'GITHUB_ACTIONS': 'true', 'V2_GATEWAY_IMAGE': boot.IMAGE,
        'V2_GATEWAY_PROVIDER': 'groq', 'V2_GATEWAY_MODEL': boot.MODEL,
        'V2_GATEWAY_REQUEST_MODEL': boot.MODEL, 'V2_GATEWAY_ENV_FILE': RAW,
    }.items():
        monkeypatch.setenv(name, value)
    for name in ('V2_GATEWAY_API_KEY', 'V2_GATEWAY_STATE_B64'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv('V2_FREELLMAPI_ROLE_ROUTES', raising=False)
    argv = ['sidecar', 'freellmapi', '--confirm-isolated-free-account', '--out', str(out)]
    selected = boot.MODEL
    if mode == 'local-handoff':
        monkeypatch.delenv('GITHUB_ACTIONS')
        argv += ['--trusted-local-host', '--campaign-id', 'a' * 24]
    if mode in ('large-model', 'local-handoff'):
        selected = 'openai/gpt-oss-120b'
        routes = {role: {'gateway': 'freellmapi', 'provider': 'groq',
                         'model': selected if role == 'auditor' else boot.MODEL}
                  for role in ('developer', 'auditor', 'orchestrator')}
        monkeypatch.setenv('V2_FREELLMAPI_ROLE_ROUTES', json.dumps(routes))
        argv += ['--pilot-role', 'auditor']
    monkeypatch.setattr(sys, 'argv', argv)
    from tests.portable_host import simulate_linux

    simulate_linux(monkeypatch, sidecar)
    monkeypatch.setattr(sidecar.os, 'umask', Mock())
    docker = Mock()
    docker.command.side_effect = lambda *args, **kwargs: (
        b'0' if mode == 'wrong-uid' else b'1000'
    ) if '--entrypoint' in args else b''
    image = {'Id': 'test-id', 'RepoDigests': [boot.IMAGE]}
    container = {
        'Image': 'test-id', 'Config': {'User': 'root' if mode == 'wrong-container-user' else 'node', 'Env': [RAW]},
        'HostConfig': {'PortBindings': {'3001/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '3001'}]}},
        'State': {'Running': False, 'OOMKilled': False, 'ExitCode': 1, 'Error': RAW},
    }
    docker.inspect.side_effect = lambda *args: image if args[0] == 'image' else container
    docker.result.return_value = (0, b'')
    monkeypatch.setattr(sidecar, 'Docker', lambda: docker)
    chown = Mock()
    monkeypatch.setattr(sidecar.subprocess, 'run', chown)
    monkeypatch.setattr(sidecar, 'host_env', lambda: {})
    admin = Mock()
    if mode == 'admin-failure':
        admin.login.side_effect = ValueError('bootstrap-not-ready')
    monkeypatch.setattr(sidecar, 'Admin', lambda port: admin)
    configure = Mock(return_value='private-unified-key')
    monkeypatch.setattr(sidecar, 'configure', configure)
    monkeypatch.setattr(sidecar, 'catalog', lambda route, key: {'status': 'LISTED'})
    native = Mock(return_value={'status': 'SYNTHETIC_NATIVE_PASS'})
    monkeypatch.setattr(sidecar, 'run', native)
    assert sidecar.main() == (0 if mode in ('success', 'large-model', 'local-handoff') else 2)
    probes = [c.args for c in docker.command.call_args_list if '--entrypoint' in c.args]
    assert len(probes) == 2
    for args in probes:
        assert args[args.index('--user') + 1] == 'node'
        assert args[args.index('--cap-drop') + 1] == 'ALL'
    starts = [c.args for c in docker.command.call_args_list if '-d' in c.args]
    if mode == 'wrong-uid':
        assert starts == []
        chown.assert_not_called()
    else:
        assert len(starts) == 1
        args = starts[0]
        assert args[args.index('--user') + 1] == 'node'
        assert args[args.index('--cap-drop') + 1] == 'ALL'
        assert args[args.index('--security-opt') + 1] == 'no-new-privileges:true'
        assert args[args.index('--publish') + 1] == '127.0.0.1:3001:3001'
        assert '--cap-add' not in args and '--privileged' not in args
        assert chown.call_args_list[0].args[0][4] == '1000:1000'
        docker.remove.assert_called_once()
    if mode in ('success', 'large-model', 'local-handoff'):
        native.assert_called_once()
        configure.assert_called_once_with(admin, selected)
        assert native.call_args.args[0].wire_model == 'groq:' + selected
        assert native.call_args.kwargs['pilot_role'] == ('auditor' if mode in ('large-model', 'local-handoff') else 'developer')
        assert native.call_args.args[0].request_model == selected
        if mode == 'local-handoff':
            assert native.call_args.kwargs['campaign_id'] == 'a' * 24
    else:
        native.assert_not_called()
        configure.assert_not_called()
        report = json.loads((out / 'summary.json').read_text())
        assert report['status'] == 'BLOCKED'
        assert report['pilot_only'] is True
        assert report['production_ready'] is False
        if mode == 'admin-failure':
            assert report['failure_reason'] == 'bootstrap-not-ready'
            assert report['container_state'] == {'Running': False, 'OOMKilled': False, 'ExitCode': 1}
        else:
            assert report['failure_reason'] == 'sidecar-bootstrap-user'
    logs = capsys.readouterr()
    assert RAW not in logs.out + logs.err
    assert 'gsk_' not in logs.out + logs.err


def test_sidecar_diagnostic_never_echoes_exception():
    assert sidecar.failure_reason(ValueError('secret-key-value')) == 'validation-failed'
    assert sidecar.failure_reason(ValueError('bootstrap-admin-token')) == 'bootstrap-admin-token'
    assert sidecar.failure_reason(OSError('secret-key-value')) == 'os-error'


@pytest.mark.parametrize('guards', [{'requestMaxTokensBudget': 32768, 'maxConsecutiveUpstreamFails': True},
    {'requestMaxTokensBudget': 32767, 'maxConsecutiveUpstreamFails': 1},
    {'requestMaxTokensBudget': 32768, 'maxConsecutiveUpstreamFails': 0}])
def test_guardrails_strict_readback(guards):
    admin = admin_mock([row()], [row(**boot.CAPS)], guards=guards)
    with pytest.raises(ValueError, match='bootstrap-guardrails-readback'):
        boot.configure(admin)
    assert not any(c.args[1] == '/api/settings/api-key' for c in admin.call.call_args_list)


@pytest.mark.parametrize('unify', [{'enabled': False, 'overrides': boot.EMPTY_OVERRIDES},
    {'enabled': True, 'overrides': {'merges': [{'into': 'other', 'keys': ['groq']}], 'splits': []}},
    {'enabled': True}])
def test_unify_exact_pinned_contract(unify):
    admin = admin_mock([row()], [row(**boot.CAPS)], unify=unify)
    with pytest.raises(ValueError, match='bootstrap-unify-readback'):
        boot.configure(admin)


@pytest.mark.parametrize('change', [{'platform': 'other'}, {'modelId': 'other'}, {'enabled': False},
    {'supportsTools': False}, {'keyCount': 2}, {'keyId': 2}, {'hasProvider': False}])
def test_exact_admin_model_required(change):
    model = {'platform': 'groq', 'modelId': boot.MODEL, 'enabled': True, 'supportsTools': True,
             'hasProvider': True, 'keyCount': 1, 'keyId': None} | change
    admin = admin_mock([row()], [row(**boot.CAPS)], models=[model])
    with pytest.raises(ValueError, match='bootstrap-model-readback'):
        boot.configure(admin)
    assert not any(c.args[1] == '/api/settings/api-key' for c in admin.call.call_args_list)
