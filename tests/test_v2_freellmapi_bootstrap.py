"""Offline tests for the exact FreeLLMAPI administrative contract."""
import json
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_external_gateway import Route
from scripts import v2_freellmapi_bootstrap as boot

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


def admin_mock(initial, final, guards=None, unify=None, key=None):
    admin = Mock(spec=boot.Admin)
    def call(method, path, body=None):
        if path == '/api/keys':
            return initial if sum(c.args[:2] == ('GET', '/api/keys') for c in admin.call.call_args_list) == 1 else final
        if method in {'PATCH', 'PUT'}:
            return {'success': True}
        if path == '/api/settings/guardrails':
            return boot.GUARDRAILS if guards is None else guards
        if path == '/api/settings/unify':
            return {'enabled': False} if unify is None else unify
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


@pytest.mark.parametrize('options', [{'guards': {}}, {'unify': {'enabled': True}}, {'key': 'gsk_invalid'}])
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
