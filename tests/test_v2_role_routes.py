"""Explicit per-role route selection; no network or credentials."""
import json

import pytest

from opencode_pipeline.v2_budget import ROLES
from opencode_pipeline.v2_external_gateway import ProbeQuota, Route
from opencode_pipeline.v2_role_routes import select_role_route
from scripts import v2_freellmapi_bootstrap as boot
from tests.test_v2_freellmapi_bootstrap import RAW, admin_mock, row

BASE = Route('freellmapi', 'groq', boot.MODEL, boot.MODEL, 3001)
LARGE = 'openai/gpt-oss-120b'


def profiles():
    return {role: {'gateway': 'freellmapi', 'provider': 'groq',
                   'model': LARGE if role == 'auditor' else boot.MODEL} for role in ROLES}


@pytest.mark.parametrize('role', ROLES)
def test_selection_and_legacy(role):
    assert select_role_route('', role, BASE, bootstrap=True) == BASE
    chosen = select_role_route(json.dumps(profiles()), role, BASE, bootstrap=True)
    assert chosen.model == profiles()[role]['model'] == chosen.request_model
    assert not chosen.qualified_dispatch
    assert chosen.provider == 'groq'
    assert chosen.gateway == 'freellmapi'
    assert boot.prepare(RAW, chosen, boot.IMAGE)[0]
    pinned = Route(chosen.gateway, chosen.provider, chosen.model, chosen.request_model, chosen.port,
                   qualified_dispatch=True)
    assert pinned.wire_model == 'groq:' + chosen.model


@pytest.mark.parametrize('raw', ['{}', 'null', '[]', ' ', '{"developer":{},"developer":{}}', 'x' * 4097])
def test_bad_configuration(raw):
    with pytest.raises(ValueError):
        select_role_route(raw, 'auditor', BASE, bootstrap=True)


@pytest.mark.parametrize('change', [{'gateway': 'direct'}, {'gateway': 'omniroute'}, {'provider': 'cerebras'},
    {'model': 'auto'}, {'model': 'openai/gpt-oss-120b:free'}, {'model': ['openai/gpt-oss-120b']},
    {'model': None}, {'fallback': 'groq'}, {'api_key': 'secret'}])
def test_reject_unreviewed_even_for_unselected_role(change):
    data = profiles()
    data['orchestrator'].update(change)
    with pytest.raises(ValueError):
        select_role_route(json.dumps(data), 'auditor', BASE, bootstrap=True)


def test_reject_extra_role_and_nonbootstrap():
    data = profiles()
    with pytest.raises(ValueError):
        select_role_route(json.dumps(data), 'auditor', BASE, bootstrap=False)
    data['extra'] = data['developer']
    with pytest.raises(ValueError):
        select_role_route(json.dumps(data), 'auditor', BASE, bootstrap=True)


def test_large_model_admin_scope_and_readback():
    caps = boot.CAPS | {'modelScope': [LARGE]}
    model = {'platform': 'groq', 'modelId': LARGE, 'enabled': True, 'supportsTools': True,
             'hasProvider': True, 'keyCount': 1, 'keyId': None}
    admin = admin_mock([row()], [row(**caps)], models=[model])
    assert boot.configure(admin, LARGE).startswith('freellmapi-')
    admin.call.assert_any_call('PATCH', '/api/keys/1', caps)
    wrong = admin_mock([row()], [row(**boot.CAPS)], models=[model])
    with pytest.raises(ValueError, match='bootstrap-route-readback'):
        boot.configure(wrong, LARGE)
    wrong = admin_mock([row()], [row(**caps)])
    with pytest.raises(ValueError, match='bootstrap-model-readback'):
        boot.configure(wrong, LARGE)


def test_cross_model_quota_not_reset(tmp_path):
    quota = ProbeQuota(tmp_path / 'quota')
    second = select_role_route(json.dumps(profiles()), 'auditor', BASE, bootstrap=True)
    # The provider ceiling is shared across models, not per model.
    for used, route in enumerate((BASE, second) * 500, start=1):
        assert quota.reserve(route, native=True).remaining == 1000 - used
    for route in (BASE, second):
        with pytest.raises(ValueError, match='gateway-local-quota-exhausted'):
            quota.reserve(route, native=True)


def test_legacy_omniroute_unchanged_but_map_cannot_route_to_it():
    omni = Route('omniroute', 'groq', boot.MODEL, 'groq/' + boot.MODEL, 20128)
    assert select_role_route('', 'developer', omni, bootstrap=False) == omni
    with pytest.raises(ValueError, match='role-route-bootstrap-required'):
        select_role_route(json.dumps(profiles()), 'developer', omni, bootstrap=False)
