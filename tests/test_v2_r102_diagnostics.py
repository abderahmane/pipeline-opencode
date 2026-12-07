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
