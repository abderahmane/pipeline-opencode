import json

import pytest

from opencode_pipeline import agent_permissions as ap
from scripts.v2_config_observe import (
    agent_summary,
    model_matches,
    model_shape,
    provider_binding,
    provider_summary,
    source_summary,
    structural_problems,
)


@pytest.mark.parametrize("kind", ["list", "truncated", "mixed"])
def test_v2_refuses_non_resolved_output(monkeypatch, tmp_path, kind):
    fake = tmp_path / "fake-opencode"
    fake.write_text("#!/usr/bin/env python3\nimport os,json\n"
                    "cfg=os.environ['OPENCODE_CONFIG_CONTENT']\n"
                    + {"list": "print(json.dumps([{'type':'inline','info':json.loads(cfg)}]))\n",
                       "truncated": "print(cfg[:-1])\n",
                       "mixed": "print('log\\n'+cfg)\n"}[kind])
    fake.chmod(0o755)
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    result = ap.verify_with_opencode(str(fake), timeout=5)
    assert len(result) == 2 and all(ok is False for _, ok, _ in result)
    assert all("non vérifiable" in detail for _, _, detail in result)


def test_sources_only_emit_structure_and_matches():
    expected = {"policies": [{"secret": "canary"}]}
    result = source_summary([{"type": "inline", "info": expected, "path": "private"}], expected)
    assert result[0]["matching_sections"] == ["policies"]
    assert "canary" not in json.dumps(result) and "private" not in json.dumps(result)


def test_agent_observation_detects_trailing_override():
    rule = {"action": "*", "resource": "*", "effect": "deny"}
    spec = {"mode": "primary", "system": "private", "permissions": [rule]}
    expected = {"agents": {"a": spec}}
    result = agent_summary([{"id": "a", **spec, "permissions": [rule, {**rule, "effect": "allow"}]}], expected)["a"]
    assert result["expected_block_found"] and not result["trailing_only_deny"]
    assert "private" not in json.dumps(result)


def test_model_shape_redacts_unexpected_values():
    actual = {"providerID": "pipeline-budget", "modelID": "developer", "token": "secret-canary"}
    result = model_shape(actual, "pipeline-budget/developer")
    assert result == {"providerID": "pipeline-budget", "modelID": "developer", "token": "<redacted>"}
    assert model_shape("pipeline-budget/developer", "pipeline-budget/developer") == "pipeline-budget/developer"
    assert "secret-canary" not in json.dumps(result)


def test_provider_observation_distinguishes_expected_and_hostile_url():
    expected = {"providers": {"pipeline-budget": {"settings": {"baseURL": "http://pipeline-budget:8080/v1"}}}}
    result = provider_summary({"providers": [{"id": "pipeline-budget", "settings": {"baseURL": "http://pipeline-budget:8080/v1", "secret-canary": "secret-value"}}, {"settings": {"baseURL": "http://hostile.invalid/v1"}}]}, expected)
    assert result["provider_id_paths"] == ["$.providers[0].id"]
    assert result["expected_url_paths"] == ["$.providers[0].settings.baseURL"]
    assert result["hostile_url_paths"] == ["$.providers[1].settings.baseURL"]
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize('actual,ok', [
    ({'providerID': 'pipeline-budget', 'id': 'developer'}, True),
    ({'providerID': 'other', 'id': 'developer'}, False),
    ({'providerID': 'pipeline-budget', 'id': 'auditor'}, False),
    ({'providerID': 'pipeline-budget', 'id': 'developer', 'variant': 'other'}, False),
    ({'providerID': 'pipeline-budget', 'modelID': 'developer'}, False),
    ('pipeline-budget/developer', False), (None, False),
])
def test_observed_model_format(actual, ok):
    assert model_matches(actual, 'pipeline-budget/developer') is ok


def test_no_model_expected():
    assert model_matches(None, None)
    assert not model_matches({}, None)


@pytest.mark.parametrize('variant,ok', [('normal', True), ('split', False), ('duplicate', False), ('other', True)])
def test_provider_same_record(variant, ok):
    url = 'http://pipeline-budget:8080/v1'
    expected = {'providers': {'pipeline-budget': {'settings': {'baseURL': url}}}}
    row = {'id': 'pipeline-budget', 'settings': {'baseURL': url}}
    rows = {'normal': [row], 'split': [{'id': 'pipeline-budget'}, {'id': 'other', 'settings': {'baseURL': url}}],
            'duplicate': [row, row], 'other': [row, {'id': 'other'}]}[variant]
    assert provider_binding({'data': rows}, expected)['binding_matches'] is ok


@pytest.mark.parametrize('variant', ['ok', 'missing-source', 'duplicate-source', 'bad-request', 'bad-model', 'late-allow', 'hidden', 'bad-rule'])
def test_structural_check_does_not_accept_wrong_observations(variant):
    rule = {'action': '*', 'resource': '*', 'effect': 'deny'}
    spec = {'mode': 'primary', 'system': 'test', 'permissions': [rule], 'model': 'pipeline-budget/developer'}
    expected = {'agents': {'a': spec}, 'policies': [rule]}
    sources = [{'type': 'inline', 'info': expected}]
    a = {'id': 'a', **spec, 'hidden': False, 'model': {'providerID': 'pipeline-budget', 'id': 'developer'},
         'request': {'body': {}, 'headers': {}, 'settings': {}}}
    if variant == 'missing-source':
        sources = []
    if variant == 'duplicate-source':
        sources *= 2
    if variant == 'bad-request':
        a['request']['headers'] = {'x': 'canary'}
    if variant == 'bad-model':
        a['model']['id'] = 'wrong'
    if variant == 'late-allow':
        a['permissions'] = [rule, {**rule, 'effect': 'allow'}]
    if variant == 'hidden':
        a['hidden'] = True
    if variant == 'bad-rule':
        a['permissions'] = [rule, {'effect': 'deny'}]
    assert bool(structural_problems(sources, [a], expected)) is (variant != 'ok')
