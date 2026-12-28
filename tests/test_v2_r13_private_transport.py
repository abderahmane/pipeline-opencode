"""Dual-model administrative readback and real transport wiring, offline."""
from __future__ import annotations

import copy
from unittest.mock import Mock

import pytest

from opencode_pipeline.v2_external_gateway import Reply, Route
from scripts import v2_freellmapi_bootstrap as boot
from scripts import v2_r13_private_transport as private
from tests.test_v2_freellmapi_bootstrap import row

KEY = 'freellmapi-' + 'c' * 48


class AdminState:
    port = 3001
    token = 'authenticated-test-admin'

    def __init__(self):
        self.keys = [row(**private.caps())]
        self.guards = copy.deepcopy(boot.GUARDRAILS)
        self.unify = {'enabled': True, 'overrides': copy.deepcopy(boot.EMPTY_OVERRIDES)}
        self.models = [{'platform': 'groq', 'modelId': m, 'enabled': True,
                        'supportsTools': True, 'hasProvider': True, 'keyCount': 1, 'keyId': 1}
                       for m in private.MODELS]
        self.key = KEY
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if method == 'PATCH':
            chosen = next(k for k in self.keys if str(k['id']) == path.rsplit('/', 1)[-1])
            chosen.update(body)
            return {'success': True}
        if method == 'PUT':
            assert path == '/api/settings/guardrails'
            self.guards = copy.deepcopy(body)
            return {'success': True}
        assert method == 'GET'
        return copy.deepcopy({'/api/keys': self.keys, '/api/settings/guardrails': self.guards,
                              '/api/settings/unify': self.unify, '/api/models': self.models,
                              '/api/settings/api-key': {'apiKey': self.key}}[path])


def route(model=boot.MODEL, qualified=True):
    return Route('freellmapi', 'groq', model, model, 3001, qualified)


def body(r):
    return {'model': r.wire_model, 'stream': False, 'max_tokens': 4096,
            'messages': [{'role': 'user', 'content': 'synthetic test'}]}


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    return AdminState()


def transport(admin):
    return private.PrivateTransport(admin, exclusive=True, confirm_free_only=True)


def test_two_models_same_verified_key(admin, monkeypatch):
    send = Mock(return_value=Reply(200, {}, b'{}'))
    monkeypatch.setattr(private, 'request', send)
    t = transport(admin)
    for model in private.MODELS:
        r = route(model)
        assert t(r, KEY, None).status == 200
        assert t(r, KEY, body(r)).status == 200
    assert send.call_count == 4
    assert t.key == KEY
    assert all(method == 'GET' for method, _ in admin.calls)
    assert admin.calls.count(('GET', '/api/models')) == 5


@pytest.mark.parametrize('fault', ['provider', 'extra-real', 'keyless', 'scope', 'cap', 'cap-type',
    'guards', 'unify', 'missing-model', 'duplicate-model', 'disabled-model', 'tools', 'key-count',
    'model-key', 'unified-key'])
def test_refuses_unreviewed_policy_before_inference(admin, monkeypatch, fault):
    send = Mock()
    monkeypatch.setattr(private, 'request', send)
    if fault == 'provider':
        admin.keys[0]['platform'] = 'other'
    elif fault == 'extra-real':
        admin.keys.append(row(2, enabled=False))
    elif fault == 'keyless':
        admin.keys.append(row(2, keyless=True))
    elif fault == 'scope':
        admin.keys[0]['modelScope'] = [boot.MODEL]
    elif fault == 'cap':
        admin.keys[0]['monthlyRequestCap'] = 0
    elif fault == 'cap-type':
        admin.keys[0]['monthlyRequestCap'] = float(private.CALL_CAP)
    elif fault == 'guards':
        admin.guards['maxConsecutiveUpstreamFails'] = 2
    elif fault == 'unify':
        admin.unify['overrides']['merges'] = ['auto']
    elif fault == 'missing-model':
        admin.models.pop()
    elif fault == 'duplicate-model':
        admin.models.append(admin.models[0].copy())
    elif fault == 'disabled-model':
        admin.models[0]['enabled'] = False
    elif fault == 'tools':
        admin.models[0]['supportsTools'] = False
    elif fault == 'key-count':
        admin.models[0]['keyCount'] = True
    elif fault == 'model-key':
        admin.models[0]['keyId'] = 2
    elif fault == 'unified-key':
        admin.key = 'invalid'
    with pytest.raises(ValueError, match='private-transport-'):
        transport(admin)
    send.assert_not_called()


@pytest.mark.parametrize('fault', ['key', 'scope', 'model', 'http', 'connection'])
def test_fail_closed_on_drift_or_transport_failure(admin, monkeypatch, fault):
    t = transport(admin)
    send = Mock(return_value=Reply(200, {}, b'{}'))
    monkeypatch.setattr(private, 'request', send)
    r = route()
    if fault == 'key':
        admin.key = 'freellmapi-' + 'd' * 48
    elif fault == 'scope':
        admin.keys[0]['modelScope'] = [boot.MODEL]
    elif fault == 'model':
        admin.models[0]['enabled'] = False
    elif fault == 'http':
        send.return_value = Reply(429, {'retry-after': '60'}, b'')
    else:
        send.side_effect = OSError('network')
    if fault == 'http':
        assert t(r, KEY, body(r)).status == 429
    else:
        with pytest.raises((ValueError, OSError)):
            t(r, KEY, body(r))
    count = 1 if fault in ('http', 'connection') else 0
    assert send.call_count == count
    with pytest.raises(ValueError, match='private-transport-blocked'):
        t(r, KEY, body(r))
    assert send.call_count == count


@pytest.mark.parametrize('change', ['key', 'route', 'model', 'stream', 'limit', 'size'])
def test_reject_unbound_request(admin, monkeypatch, change):
    t = transport(admin)
    send = Mock()
    monkeypatch.setattr(private, 'request', send)
    r, key = route(), KEY
    payload = body(r)
    if change == 'key':
        key += 'x'
    elif change == 'route':
        r = route(qualified=False)
    elif change == 'model':
        payload['model'] = 'auto'
    elif change == 'stream':
        payload['stream'] = True
    elif change == 'limit':
        payload['max_tokens'] = 5000
    else:
        payload['messages'][0]['content'] = 'x' * 65536
    with pytest.raises(ValueError, match='private-transport-'):
        t(r, key, payload)
    send.assert_not_called()


def test_explicit_configuration_and_readback(admin):
    admin.keys = [row(), row(2, keyless=True)]
    with pytest.raises(ValueError, match='configuration-authorization'):
        private.configure(admin, exclusive=True, confirm_free_only=True, authorize_configuration=False)
    assert not admin.calls
    private.configure(admin, exclusive=True, confirm_free_only=True, authorize_configuration=True)
    assert admin.keys[0] == row(**private.caps())
    assert admin.keys[1]['enabled'] is False
    assert transport(admin).key == KEY


@pytest.mark.parametrize('exclusive,free,hosted', [(False, True, False), (True, False, False), (True, True, True)])
def test_private_confirmation_required(admin, monkeypatch, exclusive, free, hosted):
    if hosted:
        monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises(ValueError, match='private-transport-authorization'):
        private.PrivateTransport(admin, exclusive=exclusive, confirm_free_only=free)
    assert not admin.calls
