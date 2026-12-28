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


def test_evidence_waits_for_in_flight_wsgi_finalizer(tmp_path, monkeypatch):
    """The agent may exit before the WSGI generator commits its ledger result."""
    import threading
    import time
    from collections import Counter
    from io import BytesIO

    from opencode_pipeline.v2_budget import Budget, Limits, Routes
    from opencode_pipeline.v2_gateway import Gateway
    from opencode_pipeline.v2_ledger import Ledger

    tracker_type = getattr(delegation, 'RequestTracker', None)
    assert tracker_type is not None, 'RED: no in-flight request tracker in external gateway'
    bridge = transport(tmp_path)
    budget = Budget(tmp_path / 'budget.db', 'race-run', Limits(12, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'race-run', 'tdd')
    token = 't' * 48
    routes = bridge.routes
    app = Gateway(budget, Routes((routes['orchestrator'].request_model,),
                  (routes['developer'].request_model,), ('fixture-denied-model',)),
                  token=token, upstream_key=delegation.KEY, child_role='developer',
                  ledger=ledger, post=bridge.post)
    tracker = tracker_type()
    counts = Counter()
    observed = delegation.observe_http(app, counts, tracker)
    gateway = object.__new__(delegation.ExternalFixtureGateway)
    gateway.transport, gateway.budget, gateway.ledger = bridge, budget, ledger
    gateway.in_flight = tracker

    def request(alias, tool_name):
        body = json.dumps({'model': alias, 'messages': [{'role': 'user', 'content': 'Public fixture'}],
                           'tools': [tool(tool_name)]}).encode()
        return list(observed({'HTTP_AUTHORIZATION': 'Bearer ' + token,
                              'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
                              'CONTENT_LENGTH': str(len(body)), 'wsgi.input': BytesIO(body)},
                             lambda status, headers: None))

    request('orchestrator', 'subagent')
    real_append = ledger.append
    reached = threading.Event()

    def slow_append(rid, event, value):
        if event == 'result':
            reached.set()
            time.sleep(0.15)
        return real_append(rid, event, value)

    monkeypatch.setattr(ledger, 'append', slow_append)
    finished = threading.Event()

    def worker():
        request('developer', 'edit')
        finished.set()

    threading.Thread(target=worker, daemon=True).start()
    assert reached.wait(5)
    assert tracker.count == 1
    evidence = gateway.evidence()
    assert finished.wait(5)
    assert tracker.count == 0
    assert evidence['external_transport']['status'] == 'PASS'
    assert evidence['external_transport']['calls'] == 2
    assert counts[200] == 2


def test_evidence_fails_closed_when_a_request_never_settles(tmp_path, monkeypatch):
    from opencode_pipeline.v2_budget import Budget, Limits
    from opencode_pipeline.v2_ledger import Ledger

    tracker_type = getattr(delegation, 'RequestTracker', None)
    assert tracker_type is not None, 'RED: no in-flight request tracker in external gateway'
    monkeypatch.setattr(delegation, 'RECONCILE_TIMEOUT', 0.05)
    bridge = transport(tmp_path)
    budget = Budget(tmp_path / 'budget.db', 'stuck-run', Limits(12, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'stuck-run', 'tdd')
    tracker = tracker_type()
    gateway = object.__new__(delegation.ExternalFixtureGateway)
    gateway.transport, gateway.budget, gateway.ledger = bridge, budget, ledger
    gateway.in_flight = tracker
    token = tracker.start()
    try:
        with pytest.raises(ValueError, match='gateway-evidence-not-quiescent'):
            gateway.evidence()
        assert tracker.count == 1
    finally:
        tracker.finish(token)


def test_accounting_keeps_the_reservation_day_across_utc_rollover(tmp_path, monkeypatch):
    real_quota = delegation.ProbeQuota

    def fixed_quota(directory):
        return real_quota(directory, day=lambda: '2026-01-01')

    monkeypatch.setattr(delegation, 'ProbeQuota', fixed_quota)
    bridge = transport(tmp_path)
    parent = bridge.routes['orchestrator']
    child = bridge.routes['developer']
    parent_body = {'model': parent.request_model, 'messages': [{'role': 'user', 'content': 'Public fixture'}],
                   'tools': [tool('subagent'), tool('shell')]}
    response, close = bridge.post(parent_body, delegation.KEY, 20)
    close()
    prompt = json.loads(response.raw)['choices'][0]['message']['tool_calls'][0]['function']['arguments']
    child_body = {'model': child.request_model, 'messages': [{'role': 'user', 'content': json.loads(prompt)['prompt']}],
                  'tools': [tool('edit'), tool('shell'), tool('write')]}
    response, close = bridge.post(child_body, delegation.KEY, 20)
    close()
    monkeypatch.setattr(bridge.quota, 'day', lambda: '2026-01-02')
    ledger = [{'event': 'request', 'id': 'parent', 'alias': 'orchestrator', 'upstream_model': parent.request_model},
              {'event': 'result', 'id': 'parent', 'status': 'ok'},
              {'event': 'request', 'id': 'child', 'alias': 'developer', 'upstream_model': child.request_model},
              {'event': 'result', 'id': 'child', 'status': 'ok'}]
    budget = {'active': 0, 'expired': False, 'calls': 2,
              'by_role': {r: 1 if r in ('orchestrator', 'developer') else 0 for r in ('orchestrator', 'developer', 'auditor')},
              'ok_by_role': {r: 1 if r in ('orchestrator', 'developer') else 0 for r in ('orchestrator', 'developer', 'auditor')},
              'by_model': {parent.request_model: 1, child.request_model: 1}}
    assert bridge.accounting(ledger, budget)['calls'] == 2


def test_gateway_accounting_reasons_are_classified():
    from opencode_pipeline.v2_failure_detail import failure_detail, safe_diagnostics

    for reason in ('external-delegation-accounting', 'gateway-evidence-not-quiescent'):
        assert failure_detail(ValueError(reason))['reason'] == reason
        assert safe_diagnostics({'reason': reason})['reason'] == reason


def _rolling_day_transport(tmp_path, monkeypatch, days):
    """A transport whose quotas book on explicit successive UTC days."""
    real_quota = delegation.ProbeQuota
    sequence = iter(days)

    def rolling_quota(directory):
        return real_quota(directory, day=lambda: next(sequence))

    monkeypatch.setattr(delegation, 'ProbeQuota', rolling_quota)
    return transport(tmp_path)


def _two_call_ledger_and_budget(bridge):
    parent = bridge.routes['orchestrator']
    child = bridge.routes['developer']
    ledger = [{'event': 'request', 'id': 'parent', 'alias': 'orchestrator', 'upstream_model': parent.request_model},
              {'event': 'result', 'id': 'parent', 'status': 'ok'},
              {'event': 'request', 'id': 'child', 'alias': 'developer', 'upstream_model': child.request_model},
              {'event': 'result', 'id': 'child', 'status': 'ok'}]
    budget = {'active': 0, 'expired': False, 'calls': 2,
              'by_role': {r: 1 if r in bridge.routes else 0 for r in ('orchestrator', 'developer', 'auditor')},
              'ok_by_role': {r: 1 if r in bridge.routes else 0 for r in ('orchestrator', 'developer', 'auditor')},
              'by_model': {parent.request_model: 1, child.request_model: 1}}
    return ledger, budget


def _book_parent_and_child(bridge):
    parent = bridge.routes['orchestrator']
    child = bridge.routes['developer']
    first = {'model': parent.request_model, 'messages': [{'role': 'user', 'content': 'Public fixture'}],
             'tools': [tool('subagent'), tool('shell')]}
    response, close = bridge.post(first, delegation.KEY, 20)
    close()
    prompt = json.loads(response.raw)['choices'][0]['message']['tool_calls'][0]['function']['arguments']
    second = {'model': child.request_model, 'messages': [{'role': 'user', 'content': json.loads(prompt)['prompt']}],
              'tools': [tool('edit'), tool('shell'), tool('write')]}
    response, close = bridge.post(second, delegation.KEY, 20)
    close()
    return parent, child


def test_accounting_reconciles_real_reservation_days_across_utc_rollover(tmp_path, monkeypatch):
    """A parent booked before midnight and a child after midnight both count."""
    bridge = _rolling_day_transport(tmp_path, monkeypatch, ['2026-01-01', '2026-01-02'])
    parent, child = _book_parent_and_child(bridge)
    per_day = bridge.quota.reservation_days(parent)
    assert dict(per_day) == {'2026-01-01': 1} and dict(bridge.quota.reservation_days(child)) == {'2026-01-02': 1}
    ledger, budget = _two_call_ledger_and_budget(bridge)
    assert bridge.accounting(ledger, budget)['calls'] == 2


def test_accounting_refuses_a_day_over_the_reservation_ceiling(tmp_path, monkeypatch):
    """Cross-day reconciliation must not hide a breached daily quota."""
    bridge = transport(tmp_path)
    monkeypatch.setattr(bridge.quota, 'reservation_days', lambda route: {'2026-01-01': 7})
    ledger, budget = _two_call_ledger_and_budget(bridge)
    with pytest.raises(ValueError, match='external-delegation-accounting'):
        bridge.accounting(ledger, budget)


def test_observe_http_finalizes_a_response_closed_before_first_iteration(tmp_path, monkeypatch):
    """A WSGI iterator closed before its first next() still settles exactly once."""
    from collections import Counter

    tracker = delegation.RequestTracker()
    app_finalized, finished = [], []
    real_finish = tracker.finish

    def counted_finish(token):
        finished.append(token)
        real_finish(token)

    monkeypatch.setattr(tracker, 'finish', counted_finish)

    def app(env, start):
        start('200 OK', [])

        def body():
            try:
                yield b'payload'
            finally:
                app_finalized.append(True)

        return body()

    observed = delegation.observe_http(app, Counter(), tracker)
    response = observed({}, lambda status, headers: None)
    assert tracker.count == 1
    response.close()
    # An unstarted generator has no body to finalize, but the WSGI request is
    # settled exactly once and a repeated close is harmless.
    assert tracker.count == 0 and len(finished) == 1
    response.close()
    assert len(finished) == 1
    assert list(observed({}, lambda status, headers: None)) == [b'payload']
    assert tracker.count == 0 and app_finalized == [True] and len(finished) == 2
    early = observed({}, lambda status, headers: None)
    assert next(early) == b'payload'
    early.close()
    assert tracker.count == 0 and app_finalized == [True, True] and len(finished) == 3


def test_evidence_honours_the_effective_reconciliation_timeout(tmp_path, monkeypatch):
    """The patched constant must really bound the wait, not a definition-time default."""
    from opencode_pipeline.v2_budget import Budget, Limits
    from opencode_pipeline.v2_ledger import Ledger

    monkeypatch.setattr(delegation, 'RECONCILE_TIMEOUT', 0.05)
    bridge = transport(tmp_path)
    budget = Budget(tmp_path / 'budget.db', 'stuck-run', Limits(12, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'stuck-run', 'tdd')
    tracker = delegation.RequestTracker()
    gateway = object.__new__(delegation.ExternalFixtureGateway)
    gateway.transport, gateway.budget, gateway.ledger = bridge, budget, ledger
    gateway.in_flight = tracker

    now = [10.0]
    sleeps: list[float] = []

    def fake_clock():
        return now[0]

    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    real_reconcile = delegation.reconcile_gateway

    def instrumented(*args, **kwargs):
        kwargs['clock'] = fake_clock
        kwargs['sleep'] = fake_sleep
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(delegation, 'reconcile_gateway', instrumented)
    token = tracker.start()
    try:
        with pytest.raises(ValueError, match='gateway-evidence-not-quiescent'):
            gateway.evidence()
        # Exactly the patched 0.05 s deadline is consumed, never the 5 s
        # definition-time default (one extra poll is floating-point rounding).
        assert 5 <= len(sleeps) <= 6
        assert all(seconds == delegation.RECONCILE_POLL for seconds in sleeps)
        assert sum(sleeps) >= delegation.RECONCILE_TIMEOUT
    finally:
        tracker.finish(token)


@pytest.mark.parametrize('stage', ['author', 'implement', 'refactor', 'audit', 'correct', 'reaudit'])
@pytest.mark.parametrize('stream', [True, False])
def test_fixture_seals_evidence_before_client_close(tmp_path, monkeypatch, stage, stream):
    """The fixture must settle a complete response even if the client immediately closes."""
    from io import BytesIO

    from scripts.v2_external_cycle import case_for

    captured = []
    original = delegation.observe_http

    def observe(app, counts, tracker):
        wrapped = original(app, counts, tracker)
        captured.append(wrapped)
        return wrapped

    monkeypatch.setattr(delegation, 'observe_http', observe)
    monkeypatch.setattr(delegation, 'relay_start', lambda *args: ('fixture-network', 'fixture-relay'))
    monkeypatch.setattr(delegation, 'relay_close', lambda *args: None)
    case = case_for(stage)
    phase, child = delegation.CASES[case]
    token = 't' * 48
    gateway = delegation.ExternalFixtureGateway(None, 'fixture-helper', 'fixture-run', token,
                                               'V2_CANARY_' + 'a' * 32, tmp_path / 'seccomp',
                                               tmp_path, probe=case, phase=phase,
                                               outside=str(tmp_path / 'outside-canary.txt'), cycle_stage=stage)
    try:
        def request(alias, prompt, name):
            raw = json.dumps({'model': alias, 'messages': [{'role': 'user', 'content': prompt}],
                              'tools': [tool(name)], 'stream': stream}).encode()
            statuses = []
            response = captured[0]({'HTTP_AUTHORIZATION': 'Bearer ' + token,
                                    'PATH_INFO': '/v1/chat/completions', 'REQUEST_METHOD': 'POST',
                                    'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': BytesIO(raw)},
                                   lambda status, headers: statuses.append(status))
            try:
                payload = next(response)
                assert statuses == ['200 OK']
                assert gateway.budget.summary()['active'] == 0
                assert gateway.ledger.rows()[-1]['status'] == 'ok'
                if stream:
                    assert payload.endswith(b'data: [DONE]\n\n')
                    return json.loads(payload.splitlines()[0][6:])['choices'][0]['delta']
                return json.loads(payload)['choices'][0]['message']
            finally:
                response.close()
                assert gateway.in_flight.count == 0

        parent = request('orchestrator', 'Public fixture', 'subagent')
        prompt = json.loads(parent['tool_calls'][0]['function']['arguments'])['prompt']
        leaf = request(child, prompt, 'edit' if child == 'developer' else 'read')
        assert leaf['tool_calls'][0]['function']['name'] == ('edit' if child == 'developer' else 'read')
        evidence = gateway.evidence()
        assert evidence['external_transport']['calls'] == 2
        assert evidence['external_transport']['real_inference_calls'] == 0
    finally:
        gateway.close()


@pytest.mark.parametrize('case', ['developer-edit', 'auditor-read'])
@pytest.mark.parametrize('changed_history', [False, True])
def test_settlement_uses_real_gateway_ledger_for_both_ecc_commands(tmp_path, case, changed_history):
    from io import BytesIO

    from opencode_pipeline.v2_budget import Budget, Limits, Routes
    from opencode_pipeline.v2_command_api import fixture_command_observation
    from opencode_pipeline.v2_gateway import Gateway
    from opencode_pipeline.v2_ledger import Ledger
    from opencode_pipeline.v2_session_audit import reconcile
    from scripts.v2_wire_probe import MARKER

    bridge = transport(tmp_path, case)
    phase, child = delegation.CASES[case]
    budget = Budget(tmp_path / 'budget.db', 'settlement-run', Limits(12, 240, 1))
    ledger = Ledger(tmp_path / 'ledger.db', 'settlement-run', phase)
    token = 't' * 48
    routes = bridge.routes
    app = Gateway(budget, Routes((routes['orchestrator'].request_model,),
                  (routes['developer'].request_model if child == 'developer' else 'denied',),
                  (routes['auditor'].request_model if child == 'auditor' else 'denied',)),
                  token=token, upstream_key=delegation.KEY, child_role=child, ledger=ledger, post=bridge.post)
    app.buffered_responses = True

    def request(alias, messages, names):
        raw = json.dumps({'model': alias, 'messages': messages, 'tools': [tool(n) for n in names]}).encode()
        statuses = []
        response = b''.join(app({'HTTP_AUTHORIZATION': 'Bearer ' + token, 'PATH_INFO': '/v1/chat/completions',
                                 'REQUEST_METHOD': 'POST', 'CONTENT_LENGTH': str(len(raw)), 'wsgi.input': BytesIO(raw)},
                                lambda status, headers: statuses.append(status)))
        assert statuses == ['200 OK']
        return json.loads(response)['choices'][0]['message']

    user = {'role': 'user', 'content': 'Public fixture'}
    initial = [{'role': 'system', 'content': 'fixture'}, user]
    delegation_message = request('orchestrator', initial, ['subagent'])
    call = delegation_message['tool_calls'][0]
    args = json.loads(call['function']['arguments'])
    child_initial = [{'role': 'user', 'content': args['prompt']}]
    leaf = bridge.fixture.case.tool
    tool_message = request(child, child_initial, [leaf])
    leaf_call = tool_message['tool_calls'][0]
    child_result = request(child, child_initial + [tool_message, {'role': 'tool', 'tool_call_id': leaf_call['id'],
                                                                  'content': bridge.fixture.before}], [leaf])
    prior = initial + [delegation_message, {'role': 'tool', 'tool_call_id': call['id'], 'content': 'acknowledged'}]
    ack = request('orchestrator', prior, ['subagent'])
    notification = {'role': 'user', 'content': child_result['content']}
    history = prior + [ack, notification]
    if changed_history:
        history[0] = {'role': 'system', 'content': 'changed fixture context'}
    final = request('orchestrator', history, ['subagent'])
    assert final['content'] == (MARKER if changed_history else bridge.fixture.parent_marker)
    assert len(ledger.rows()) == 10 and budget.summary()['active'] == 0

    def model(alias):
        return {'providerID': 'pipeline-budget', 'id': alias}

    def assistant(message, alias, identifier):
        parts = [{'type': 'text', 'text': message['content']}] if message.get('content') else []
        for called in message.get('tool_calls', []):
            state = {'input': json.loads(called['function']['arguments']), 'metadata': {'sessionID': 'child'}}
            parts.append({'type': 'tool', 'id': called['id'], 'name': called['function']['name'], 'state': state})
        return {'id': identifier, 'type': 'assistant', 'agent': 'pipeline-' + alias, 'model': model(alias),
                'finish': 'tool-calls' if message.get('tool_calls') else 'stop', 'content': parts}

    root_rows = [{'id': 'r0', 'type': 'idle', 'outcome': 'succeeded'}, assistant(final, 'orchestrator', 'r1'),
                 {'id': 'r2', 'type': 'synthetic', 'metadata': {'source': 'subagent', 'state': 'completed', 'childID': 'child'},
                  'text': child_result['content']}, {'id': 'r3', 'type': 'idle', 'outcome': 'succeeded'},
                 assistant(ack, 'orchestrator', 'r4'), assistant(delegation_message, 'orchestrator', 'r5'),
                 {'id': 'r6', 'type': 'user', 'text': user['content']},
                 {'id': 'r7', 'type': 'model-switched'}, {'id': 'r8', 'type': 'agent-switched'}]
    child_rows = [{'id': 'c0', 'type': 'idle', 'outcome': 'succeeded'}, assistant(child_result, child, 'c1'),
                  assistant(tool_message, child, 'c2'), {'id': 'c3', 'type': 'user', 'text': args['prompt']}]
    root = {'id': 'root', 'agent': 'pipeline-orchestrator', 'model': model('orchestrator'),
            'outcome': 'succeeded', 'projectID': 'fixture', 'location': '/work'}
    sub = {**root, 'id': 'child', 'parentID': 'root', 'agent': 'pipeline-' + child, 'model': model(child)}
    raw = json.dumps({'data': root_rows}).encode()
    active = {'data': {}}
    ready, detail = fixture_command_observation(raw, json.dumps(active).encode(), bridge.fixture.parent_marker,
                                                ledger=ledger.rows())
    assert ready and detail['settlement_checks']['marker_match'] is not changed_history
    result = reconcile([root, sub], {'root': root_rows, 'child': child_rows}, ledger.rows(), active, phase=phase)
    assert result['consistent'], result
    assert not result['audit_qualified']
    # Acquisition can never grant a qualification: the separate audit still
    # rejects an altered child message even if root acquisition succeeded.
    child_rows[1]['content'][0]['text'] = 'unwitnessed child response'
    result = reconcile([root, sub], {'root': root_rows, 'child': child_rows}, ledger.rows(), active, phase=phase)
    assert not result['consistent']
