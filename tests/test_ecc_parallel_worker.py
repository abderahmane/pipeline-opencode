from __future__ import annotations

from dataclasses import replace

import pytest

from opencode_pipeline import (
    budgets,
    ecc,
    ecc_parallel_worker,
    opencode_runner,
    origin_runtime,
)
from opencode_pipeline.ecc_parallel_supervisor import AuditRequest


@pytest.fixture
def worker(config, monkeypatch, tmp_path):
    monkeypatch.delenv('AGENT_RUNNER_URL', raising=False)
    monkeypatch.delenv('PIPELINE_CGROUP_REQUIRED', raising=False)
    monkeypatch.delenv('PIPELINE_CGROUP_KILL', raising=False)
    config.ecc_enabled = True
    config.ecc_secondary_timeout_sec = 20
    request = AuditRequest('job1', 'security', ecc._Snapshot('tree', 'head', 'branch'),
                           'security-model', ecc.SECURITY_PROMPT, ecc.ECC_SECURITY_COMMAND,
                           budgets.now() + 10)
    calls = []

    def runner(repo, prompt, model, timeout, log, **kwargs):
        calls.append((repo, prompt, model, timeout, log, kwargs))
        kwargs['on_attempt'](1, 1, 0, 0.25, model)
        return 0, 'VERDICT: PASS'

    monkeypatch.setattr(ecc_parallel_worker, 'run_task', runner)
    return config, request, calls, tmp_path


def test_real_writable_mount_refused_before_runner(worker):
    config, request, calls, path = worker
    (path / '.git').mkdir()
    assert ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request) is None
    assert not calls


def test_single_attempt_and_existing_ecc_prompt(worker, monkeypatch):
    config, request, calls, path = worker
    monkeypatch.setattr(ecc_parallel_worker, '_readonly_mount', lambda path: True)
    receipt = ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request)
    assert receipt is not None and receipt.job_id == request.job_id
    assert receipt.duration_sec == 0.25 and receipt.output == 'VERDICT: PASS'
    assert not hasattr(receipt, 'readonly_verified') and not hasattr(receipt, 'processes_stopped')
    repo, prompt, model, timeout, _, kwargs = calls[0]
    assert repo == path and prompt == ecc.SECURITY_PROMPT and model == request.model
    assert 1 <= timeout <= 10
    assert kwargs['max_tries'] == 1 and kwargs['fallback'] is None
    assert kwargs['command'] == ecc.ECC_SECURITY_COMMAND
    assert kwargs['deadline_monotonic'] == request.deadline


@pytest.mark.parametrize('flag', ['PIPELINE_CGROUP_KILL', 'PIPELINE_CGROUP_REQUIRED'])
def test_no_cgroup_opt_out(worker, monkeypatch, flag):
    config, request, calls, path = worker
    monkeypatch.setattr(ecc_parallel_worker, '_readonly_mount', lambda path: True)
    monkeypatch.setenv(flag, 'false')
    assert ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request) is None
    assert not calls


def test_expired_request_refused(worker, monkeypatch):
    config, request, calls, path = worker
    monkeypatch.setattr(ecc_parallel_worker, '_readonly_mount', lambda path: True)
    request = replace(request, deadline=budgets.now())
    assert ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request) is None
    assert not calls


@pytest.mark.parametrize('ledger', ['run', 'origin'])
def test_no_inherited_accounting_context(worker, monkeypatch, ledger):
    config, request, calls, path = worker
    monkeypatch.setattr(ecc_parallel_worker, '_readonly_mount', lambda path: True)
    try:
        if ledger == 'run':
            budgets.begin_ledger()
        else:
            origin_runtime.begin('log')
        assert ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request) is None
        assert not calls
    finally:
        budgets.end_ledger()
        origin_runtime.end()


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'model', 'code'])
def test_ambiguous_attempt_never_becomes_observation(worker, monkeypatch, fault):
    config, request, _, path = worker
    monkeypatch.setattr(ecc_parallel_worker, '_readonly_mount', lambda path: True)

    def runner(*args, **kwargs):
        if fault != 'missing':
            kwargs['on_attempt'](1, 1, 1 if fault == 'code' else 0, 0.25,
                                 'wrong' if fault == 'model' else request.model)
        if fault == 'duplicate':
            kwargs['on_attempt'](2, 2, 0, 0.25, request.model)
        return 0, 'VERDICT: PASS'

    monkeypatch.setattr(ecc_parallel_worker, 'run_task', runner)
    assert ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request) is None


def test_real_runner_attempt_callback_with_fake_local_process(worker, monkeypatch):
    config, request, _, path = worker
    monkeypatch.setattr(ecc_parallel_worker, '_readonly_mount', lambda path: True)
    monkeypatch.setattr(ecc_parallel_worker, 'run_task', opencode_runner.run_task)
    calls = []

    def fake_process(*args, **kwargs):
        calls.append(kwargs['timeout'])
        kwargs['stdout'].write('VERDICT: PASS')
        return type('Process', (), {'returncode': 0})()

    monkeypatch.setattr(opencode_runner, 'run_in_process_group', fake_process)
    result = ecc_parallel_worker.observe_v1_attempt(path, path / 'log', config, request)
    assert result is not None and result.exit_code == 0
    assert result.output.strip() == 'VERDICT: PASS' and len(calls) == 1
    assert origin_runtime.summary() is None and budgets.ledger_summary() is None
