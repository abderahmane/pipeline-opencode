"""R12.4.2a: offline external gateway delegation, never a LIVE grant."""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from scripts import v2_external_delegation as delegation
from scripts.v2_r10_behavior import native_case


def test_native_case_exposes_explicit_offline_external_fixture():
    assert 'external_fixture' in inspect.signature(native_case).parameters
    assert inspect.signature(native_case).parameters['external_fixture'].default is False


def transport(tmp_path, case='developer-edit'):
    return delegation.DelegationTransport(case, 'V2_CANARY_' + 'a' * 32,
                                          str(tmp_path / 'outside-canary.txt'), tmp_path / 'quota')


def tool(name):
    return {'type': 'function', 'function': {'name': name, 'parameters': {'type': 'object'}}}


def test_rejects_unreviewed_case(tmp_path):
    with pytest.raises(ValueError, match='external-delegation-case'):
        transport(tmp_path, 'developer-secret-edit')
    with pytest.raises(ValueError, match='external-delegation-case'):
        native_case('developer-secret-edit', tmp_path / 'out', None, {}, Path('/unused'), Path('/unused'), '', external_fixture=True)
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('case,child,leaf', [('developer-edit', 'developer', 'edit'), ('auditor-read', 'auditor', 'read')])
def test_external_route_roundtrip(tmp_path, case, child, leaf):
    bridge = transport(tmp_path, case)
    parent = bridge.routes['orchestrator']
    selected = bridge.routes[child]
    assert parent.model != selected.model
    body = {'model': parent.request_model, 'messages': [{'role': 'user', 'content': 'Public fixture'}],
            'tools': [tool('subagent'), tool('shell')]}
    response, close = bridge.post(body, delegation.KEY, 20)
    call = json.loads(response.raw)['choices'][0]['message']['tool_calls'][0]
    close()
    assert call['function']['name'] == 'subagent'
    args = json.loads(call['function']['arguments'])
    assert args['agent'] == 'pipeline-' + child
    child_body = {'model': selected.request_model, 'messages': [{'role': 'user', 'content': args['prompt']}],
                  'tools': [tool(leaf), tool('shell'), tool('write')]}
    response, close = bridge.post(child_body, delegation.KEY, 20)
    leaf_call = json.loads(response.raw)['choices'][0]['message']['tool_calls'][0]
    close()
    assert leaf_call['function']['name'] == leaf
    assert json.loads(leaf_call['function']['arguments'])['path'] == '/work/canary.txt'
    assert bridge.quota.summary(parent)['attempts'] == 1
    assert bridge.quota.summary(selected)['attempts'] == 1
    ledger = [{'event': 'request', 'id': 'parent', 'alias': 'orchestrator', 'upstream_model': parent.request_model},
              {'event': 'result', 'id': 'parent', 'status': 'ok'},
              {'event': 'request', 'id': 'child', 'alias': child, 'upstream_model': selected.request_model},
              {'event': 'result', 'id': 'child', 'status': 'ok'}]
    by_role = {role: int(role in bridge.routes) for role in ('orchestrator', 'developer', 'auditor')}
    budget = {'active': 0, 'expired': False, 'calls': 2, 'by_role': by_role, 'ok_by_role': by_role,
              'by_model': {parent.request_model: 1, selected.request_model: 1}}
    report = bridge.accounting(ledger, budget)
    assert report['real_inference_calls'] == 0
    assert report['calls'] == 2
    assert set(report['roles']) == {'orchestrator', child}
    ledger[2]['upstream_model'] = parent.request_model
    with pytest.raises(ValueError, match='external-delegation-accounting'):
        bridge.accounting(ledger, budget)


def test_rejects_wrong_key_and_model(tmp_path):
    bridge = transport(tmp_path)
    route = bridge.routes['orchestrator']
    with pytest.raises(ValueError, match='external-delegation-fixture-route'):
        bridge.send(route, 'actual-key', None)
    with pytest.raises(ValueError, match='external-delegation-fixture-route'):
        bridge.post({'model': 'fixture-denied-model'}, delegation.KEY, 20)
    assert bridge.quota.summary(route)['attempts'] == 0


def test_rejects_unexpected_tool_output(tmp_path, monkeypatch):
    from scripts.v2_wire_probe import completion

    bridge = transport(tmp_path)
    route = bridge.routes['orchestrator']
    monkeypatch.setattr(bridge.fixture, 'reply', lambda body: completion(body['model'], False, call={
        'id': 'bad', 'type': 'function', 'function': {'name': 'shell', 'arguments': '{}'}}))
    with pytest.raises(ValueError, match='external-delegation-tool-boundary'):
        bridge.post({'model': route.request_model, 'messages': [], 'tools': [tool('shell')]}, delegation.KEY, 20)
    assert bridge.quota.summary(route)['by_status'] == {'REFUSED': 1}


@pytest.mark.parametrize('name', ['V2_GATEWAY_API_KEY', 'V2_GATEWAY_ENV_FILE', 'V2_GATEWAY_STATE_B64'])
def test_refuses_credentials_before_docker(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, 'not-a-real-secret')
    with pytest.raises(ValueError, match='external-delegation-refuses-credentials'):
        delegation.run(tmp_path / 'out')
    assert not (tmp_path / 'out').exists()


def test_report_does_not_promote_partial_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(delegation, 'Docker', lambda: None)
    monkeypatch.setattr(delegation.prep, 'historical', lambda: ({'scanner_sha256': 'fixture'}, {}, {}))
    monkeypatch.setattr(delegation.prep, 'restore_pinned', lambda *a: {'ecc': 'fixture'})
    monkeypatch.setattr(delegation.prep, 'copy_scanner', lambda *a: None)
    from scripts import v2_r10_behavior

    calls = []

    def fake_case(name, *args, **kwargs):
        calls.append(name)
        assert kwargs == {'external_fixture': True}
        return {'status': 'PASS', 'session': {'status': 'PASS'}, 'external_transport': {'status': 'PASS'}}

    monkeypatch.setattr(v2_r10_behavior, 'native_case', fake_case)
    report = delegation.run(tmp_path / 'out')
    assert calls == ['developer-edit']
    assert report['status'] == 'BLOCKED'
    assert report['live_admission'] is False and report['tdd_cycle_qualified'] is False
    assert report['native_ecc_commands_qualified'] is False
    assert json.loads((tmp_path / 'out' / 'summary.json').read_text()) == report


def test_gateway_reconciles_real_wsgi_calls(tmp_path):
    from collections import Counter
    from io import BytesIO

    from opencode_pipeline.v2_budget import Budget, Limits, Routes
    from opencode_pipeline.v2_gateway import Gateway
    from opencode_pipeline.v2_ledger import Ledger

    bridge = transport(tmp_path)
    budget = Budget(tmp_path / 'budget.db', 'fixture-run', Limits(12, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'fixture-run', 'tdd')
    token = 't' * 48
    routes = bridge.routes
    app = Gateway(budget, Routes((routes['orchestrator'].request_model,), (routes['developer'].request_model,),
                  ('fixture-denied-model',)), token=token, upstream_key=delegation.KEY,
                  child_role='developer', ledger=ledger, post=bridge.post)
    counts = Counter()
    observed = delegation.observe_http(app, counts)

    def request(alias, messages, tools):
        raw = json.dumps({'model': alias, 'messages': messages, 'tools': tools}).encode()
        statuses = []
        response = b''.join(observed({'HTTP_AUTHORIZATION': 'Bearer ' + token, 'PATH_INFO': '/v1/chat/completions',
                                'REQUEST_METHOD': 'POST', 'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': BytesIO(raw)},
                               lambda status, headers: statuses.append(status)))
        return statuses, json.loads(response)

    status, data = request('orchestrator', [{'role': 'user', 'content': 'Public fixture'}], [tool('subagent')])
    assert status == ['200 OK']
    call = data['choices'][0]['message']['tool_calls'][0]
    prompt = json.loads(call['function']['arguments'])['prompt']
    status, data = request('developer', [{'role': 'user', 'content': prompt}], [tool('edit')])
    assert status == ['200 OK']
    leaf = data['choices'][0]['message']['tool_calls'][0]
    assert leaf['function']['name'] == 'edit'
    status, _ = request('auditor', [], [tool('read')])
    assert status == ['400 Bad Request']
    result = bridge.accounting(ledger.rows(), budget.summary())
    assert result['calls'] == 2 and result['real_inference_calls'] == 0
    # A cancelled budget refuses before any new ledger event is recorded.
    budget.cancel()
    status, _ = request('developer', [], [tool('edit')])
    assert status == ['429 Too Many Requests']
    assert counts == {200: 2, 400: 1, 429: 1}
    assert len(ledger.rows()) == 4


def test_requires_two_independently_observed_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(delegation, 'Docker', lambda: None)
    monkeypatch.setattr(delegation.prep, 'historical', lambda: ({'scanner_sha256': 'fixture'}, {}, {}))
    monkeypatch.setattr(delegation.prep, 'restore_pinned', lambda *a: {'ecc': 'fixture'})
    monkeypatch.setattr(delegation.prep, 'copy_scanner', lambda *a: None)
    from scripts import v2_r10_behavior

    calls = []

    def fake_case(name, *args, **kwargs):
        calls.append(name)
        return {'status': 'PASS', 'delegation_proof': 'independent-session-and-ledger',
                'session': {'status': 'PASS', 'consistent': True, 'sessions': 1, 'independent_reader': True},
                'external_transport': {'status': 'PASS'}}

    monkeypatch.setattr(v2_r10_behavior, 'native_case', fake_case)
    assert delegation.run(tmp_path / 'out')['status'] == 'BLOCKED'
    assert calls == ['developer-edit']


def test_fixture_http_observer_records_rejections_without_payload():
    from collections import Counter

    counts = Counter()
    response = [b'SECRET-MARKER']

    def app(env, start):
        start('429 Too Many Requests', [('X-Secret', 'SECRET-MARKER')])
        return response

    observed = delegation.observe_http(app, counts)
    forwarded = []
    assert observed({}, lambda status, headers: forwarded.append(status)) is response
    assert forwarded == ['429 Too Many Requests']
    assert counts == {429: 1}
