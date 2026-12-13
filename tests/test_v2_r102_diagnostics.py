from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from opencode_pipeline.v2_failure_detail import AgentExit, failure_detail
from opencode_pipeline.v2_gateway_run import GatewayRun
from opencode_pipeline.v2_runner import (
    CONTEXT,
    MODEL,
    PROMPT,
    PilotContext,
    run_task_v2,
)
from scripts import v2_fault_rehearsal
from scripts import v2_r10_behavior as behavior


@pytest.mark.parametrize(('exc', 'reason'), [
    (ValueError('direct-ledger-mismatch'), 'direct-ledger-mismatch'),
    (ValueError('secret token sk-example'), 'unclassified'),
    (ValueError('arbitrary-secret'), 'unclassified'),
    (subprocess.TimeoutExpired(['secret command'], 10), 'timeout'),
    (OSError(5, 'private path'), 'unclassified'),
])
def test_failure_detail_does_not_expose_untrusted_exception(exc, reason):
    result = failure_detail(exc)
    assert result['reason'] == reason
    assert 'secret' not in json.dumps(result) and 'private path' not in json.dumps(result)


def test_agent_exit_code_is_reported_without_output():
    assert failure_detail(AgentExit('agent-cli-exit', 1)) == {
        'error': 'AgentExit', 'reason': 'agent-cli-exit', 'exit_code': 1}
    assert 'exit_code' not in failure_detail(AgentExit('agent-cli-exit', 1000))


def test_gateway_diagnostics_accept_only_bounded_metadata():
    gateway = GatewayRun.__new__(GatewayRun)
    gateway.name, gateway.run_id, gateway.phase = 'gateway', 'run', 'tdd'
    good = {'requests': 2, 'results': 1, 'successful': 0, 'fixture_exists': False}
    gateway.docker = SimpleNamespace(command=lambda *a, **k: json.dumps(good).encode())
    assert gateway.diagnostic() == good
    for bad in (good | {'token': 'secret'}, good | {'requests': True}, good | {'requests': 101}):
        gateway.docker = SimpleNamespace(command=lambda *a, bad=bad, **k: json.dumps(bad).encode())
        with pytest.raises(ValueError, match='gateway-diagnostic-shape'):
            gateway.diagnostic()


def test_runner_logs_safe_failure_without_changing_refusal(tmp_path, monkeypatch):
    from opencode_pipeline import v2_runner
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    def refused():
        raise ValueError('ambient-provider-or-docker-credentials')
    monkeypatch.setattr(v2_runner, 'host_env', refused)
    token = CONTEXT.set(PilotContext(tmp_path, tmp_path, tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64, True))
    try:
        code, text = run_task_v2(tmp_path, PROMPT, MODEL, 60, tmp_path/'log')
        assert (code, text) == (125, 'v2-run-refused')
        first, detail = (tmp_path/'log').read_text().splitlines()
        assert first == text
        assert json.loads(detail) == {'step': 'preflight', 'error': 'ValueError', 'reason': 'ambient-provider-or-docker-credentials'}
    finally:
        CONTEXT.reset(token)


def test_changed_source_invalidates_cell_cache(tmp_path, monkeypatch):
    lock = {'content_key': 'lock', 'images': {'agent': {'image_id': 'agent'}, 'test': {'image_id': 'test'}}}
    monkeypatch.setattr(behavior, 'load_lock', lambda *a: lock)
    calls = []
    def run(name, out, *args):
        calls.append(name)
        return {'case': name, 'status': 'PASS', 'image': 'agent'}
    monkeypatch.setattr(behavior, 'native_case', run)
    monkeypatch.setattr(behavior, 'sandbox_case', lambda *a: {'case': 'test-sandbox', 'status': 'PASS', 'image': 'test'})
    monkeypatch.setattr(v2_fault_rehearsal, 'rehearsal', lambda *a: {'status': 'PASS'})
    args = (None, tmp_path/'lock', tmp_path/'seccomp', tmp_path/'scanner', 'a'*64)
    initial = behavior.behavior_gate(tmp_path/'first', *args, source_sha256='a'*64)
    assert len(calls) == len(behavior.MATRIX)
    calls.clear()
    behavior.behavior_gate(tmp_path/'same', *args, previous=initial, source_sha256='a'*64)
    assert not calls
    behavior.behavior_gate(tmp_path/'changed', *args, previous=initial, source_sha256='b'*64)
    assert len(calls) == len(behavior.MATRIX)


def test_failed_agent_stream_captured_before_removal():
    from threading import Event

    from opencode_pipeline.v2_direct_sessions import agent_snapshot

    release = Event()
    calls = []
    class Docker:
        def result(self, *args, **kwargs):
            if args[0] == 'start':
                assert release.wait(5)
                return 1, b'{"type":"error","error":{"name":"ProviderModelNotFoundError","message":"private-api-secret"}}'
            assert args[-1] == '/tmp/r10-cli-exit'
            return 0, b'1'
        def command(self, *args, **kwargs):
            assert args[-1] == '/tmp/r10-release'
            calls.append('release')
            release.set()
            return b''
        def remove(self, name):
            assert release.is_set()
            calls.append('remove')
    volume = SimpleNamespace(name='test', docker=Docker(), create=lambda *a, **kw: None)
    with pytest.raises(AgentExit) as raised:
        agent_snapshot(volume, 'image', 'network', '{}', 'prompt', 'token', 10, ())
    detail = failure_detail(raised.value)
    assert calls == ['release', 'remove']
    assert detail['exit_code'] == 1
    assert detail['agent'] == {'output_received': True, 'categories': ['model-not-found']}
    assert 'private-api-secret' not in json.dumps(detail)


def test_catalog_and_inference_http_diagnostics_are_distinct(tmp_path):
    from opencode_pipeline.v2_budget import Budget, Limits, Routes
    from opencode_pipeline.v2_failure_detail import (
        CatalogHTTPError,
        gateway_rows_diagnostic,
        safe_diagnostics,
    )
    from opencode_pipeline.v2_gateway import Gateway
    from opencode_pipeline.v2_ledger import Ledger
    from tests.test_v2_gateway import TOKEN, Response, request
    for n, refusal in enumerate((CatalogHTTPError(403), Response(429), ValueError('untrusted private-api-secret'))):
        run = f'case{n}'
        ledger = Ledger(tmp_path/f'{run}-ledger', run, 'tdd')
        budget = Budget(tmp_path/f'{run}-budget', run, Limits(2, 60, 1))
        def post(*args, refusal=refusal):
            if isinstance(refusal, Exception):
                raise refusal
            return refusal, lambda: None
        gateway = Gateway(budget, Routes(('main',), ('dev',), ('audit',)), token=TOKEN,
                          upstream_key='private-api-secret', child_role='developer', post=post, ledger=ledger)
        _, body = request(gateway)
        b''.join(body)
        detail = safe_diagnostics({'gateway': gateway_rows_diagnostic(ledger.rows())})['gateway']
        assert detail['requests'] == detail['results'] == 1 and detail['successful'] == 0
        if n == 0:
            assert detail['http_statuses'] == []
            assert detail['transport_errors'] == [{'reason':'direct-provider-catalog-unavailable','catalog_http_status':403}]
        elif n == 1:
            assert detail['http_statuses'] == [429] and detail['transport_errors'] == []
        else:
            assert detail['transport_errors'] == [{'reason':'transport-unclassified'}]
        assert 'private-api-secret' not in json.dumps(detail)


def test_actions_diagnostic_filter_removes_untrusted_fields():
    from opencode_pipeline.v2_failure_detail import safe_diagnostics
    value = {'reason':'agent-cli-exit','exit_code':1,'raw':'secret',
             'agent':{'output_received':True,'categories':['model-not-found','secret',{}]},
             'gateway':{'available':True,'requests':1,'http_statuses':[429, 'secret',True],
                        'transport_errors':[{'reason':'direct-provider-price-unverified','raw':'secret'},
                                            {'reason':'secret'}]}}
    assert safe_diagnostics(value) == {'reason':'agent-cli-exit','exit_code':1,
        'agent':{'output_received':True,'categories':['model-not-found']},
        'gateway':{'available':True,'requests':1,'http_statuses':[429],
                   'transport_errors':[{'reason':'direct-provider-price-unverified'}]}}


def test_safe_diagnostics_keeps_partial_gateway_counters_without_command():
    """A gateway-evidence failure has no command block; its counters must survive."""
    import json

    from opencode_pipeline.v2_failure_detail import safe_diagnostics

    value = {'reason': 'gateway-evidence', 'failed_step': 'gateway-evidence',
             'partial_gateway': {'requests': 2, 'results': 1,
                 'flags': {'delegation_issued': True, 'tool_issued': True, 'tool_result': False,
                           'child_requests': 1, 'errors': 0, 'in_flight': 1},
                 'raw': 'private-secret'}}
    detail = safe_diagnostics(value)
    assert 'command' not in detail
    assert detail['partial_gateway'] == {'requests': 2, 'results': 1,
        'flags': {'delegation_issued': True, 'tool_issued': True, 'tool_result': False,
                  'child_requests': 1, 'errors': 0, 'in_flight': 1}}
    assert 'private-secret' not in json.dumps(detail)

    fallback = safe_diagnostics({'partial_gateway': {
        'available': False, 'requests': 1, 'http_statuses': [200, 'secret'],
        'flags': {'delegation_issued': 'secret'}}})
    assert fallback == {'partial_gateway': {'available': False, 'requests': 1, 'http_statuses': [200]}}
