from __future__ import annotations

import subprocess
import sys
from dataclasses import replace

import pytest

from opencode_pipeline import budgets, ecc, origin_runtime
from opencode_pipeline.ecc_parallel import AuditEvidence
from opencode_pipeline.ecc_parallel_supervisor import (
    AuditReceipt,
    AuditUnavailable,
    run_candidate_pair,
)
from tests.test_ecc import _repo
from tests.test_origin_budget import ROOT, Reader
from tests.test_origin_runtime import observation as observation


@pytest.fixture
def setup_pair(observation, tmp_path, monkeypatch):
    config, store = observation
    monkeypatch.delenv('AGENT_RUNNER_URL', raising=False)
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_reviews_fail_closed = True
    config.ecc_secondary_timeout_sec = 20
    origin_runtime.configure(config, Reader(), [{'row_number': 3}], resume=False)
    budgets.begin_ledger()
    try:
        yield config, store, _repo(tmp_path), budgets.TaskBudget(3, total_sec=40)
    finally:
        budgets.end_ledger()


class Backend:
    """Trusted fixture adapter only; no containment proof for OpenCode."""

    def __init__(self, store, fault=None, repo=None):
        self.store = store
        self.fault = fault
        self.repo = repo
        self.events = []
        self.handles = []

    def prepare(self, request):
        handle = Handle(self, request)
        self.handles.append(handle)
        return handle


class Handle:
    def __init__(self, backend, request):
        self.backend = backend
        self.request = request

    def start(self):
        assert self.backend.store.usage(ROOT).pending == 2
        self.backend.events.append(('start', self.request.phase))
        if self.backend.fault == 'partial-launch' and self.request.phase == 'review':
            raise OSError('partial start')

    def collect(self, deadline):
        assert self.backend.events[:2] == [('start', 'security'), ('start', 'review')]
        assert deadline == self.request.deadline
        phase = self.request.phase
        self.backend.events.append(('collect', phase))
        fault = self.backend.fault if phase == 'security' else None
        if fault == 'missing':
            return None
        if fault == 'cancel':
            raise KeyboardInterrupt
        if fault == 'mutate':
            (self.backend.repo / 'feature.txt').write_text('unexpected write')
        evidence = AuditEvidence(phase, self.request.snapshot, 0, 'VERDICT: PASS', True, True, False)
        if fault == 'infra-error':
            evidence = replace(evidence, exit_code=75, output='')
        if fault == 'fail':
            evidence = replace(evidence, output='VERDICT: FAIL')
        if fault == 'duplicate-pass':
            evidence = replace(evidence, output='VERDICT: PASS\nVERDICT: PASS')
        if fault == 'conflicting':
            evidence = replace(evidence, output='VERDICT: FAIL\nVERDICT: PASS')
        if fault == 'unknown-cleanup':
            evidence = replace(evidence, processes_stopped=False)
        if fault == 'no-readonly':
            evidence = replace(evidence, readonly_verified=False)
        result = AuditReceipt(self.request.job_id, self.request.model, 1, 0.25, evidence)
        if fault == 'wrong-job':
            result = replace(result, job_id='other')
        if fault == 'wrong-model':
            result = replace(result, model='other')
        if fault == 'hidden-retry':
            result = replace(result, attempts=2)
        if fault == 'bad-duration':
            result = replace(result, duration_sec=float('nan'))
        if fault == 'large-output':
            result = replace(result, evidence=replace(evidence, output='x' * (256 * 1024 + 1)))
        return result

    def stop(self, deadline):
        self.backend.events.append(('stop', self.request.phase))
        if self.request.phase == 'security' and self.backend.fault == 'cleanup-error':
            raise OSError('cleanup')
        if self.request.phase == 'security' and self.backend.fault == 'cleanup-cancel':
            raise KeyboardInterrupt
        return True


def run(setup_pair, fault=None, **kwargs):
    config, store, repo, budget = setup_pair
    backend = Backend(store, fault, repo)
    outcome = run_candidate_pair(repo, config, backend, task_budget=budget, **kwargs)
    return outcome, backend


def test_reserve_before_both_and_account_once(setup_pair):
    config, store, _, budget = setup_pair
    config.ecc_model_security = 'security-model'
    config.ecc_model_review = 'review-model'
    result, backend = run(setup_pair)
    assert result.security_verdict == result.review_verdict == 'PASS'
    assert not result.blocked and result.tree_clean
    assert backend.events == [('start', 'security'), ('start', 'review'), ('collect', 'security'),
                              ('collect', 'review'), ('stop', 'security'), ('stop', 'review')]
    assert backend.handles[0].request.model == 'security-model'
    assert backend.handles[1].request.model == 'review-model'
    usage = store.usage(ROOT)
    assert (usage.calls, usage.pending, usage.ai_ms, usage.internal) == (2, 0, 500, 0)
    summary = budgets.ledger_summary()
    assert summary['calls'] == 2 and summary['total_sec'] == 0.5
    assert budget.ai_calls == 2 and budget.ai_seconds == 0.5


def test_security_block_still_accounts_for_review(setup_pair):
    result, _ = run(setup_pair, 'fail')
    assert result.security_verdict == 'FAIL' and result.blocked_by_fail
    assert result.review_verdict is None and not result.review_done
    assert budgets.ledger_summary()['calls'] == 2
    assert setup_pair[1].usage(ROOT).pending == 0


@pytest.mark.parametrize('fault', ['missing', 'wrong-job', 'wrong-model', 'hidden-retry', 'bad-duration', 'large-output'])
def test_invalid_receipt_retains_reservation_and_accounts_peer(setup_pair, fault):
    result, backend = run(setup_pair, fault)
    assert result.blocked and not result.tree_clean and not result.fixable
    assert backend.events[-2:] == [('stop', 'security'), ('stop', 'review')]
    assert setup_pair[1].usage(ROOT).pending == 1
    assert budgets.ledger_summary()['calls'] == 1
    assert origin_runtime.summary()['complete'] is False


@pytest.mark.parametrize('fault', ['unknown-cleanup', 'cleanup-error', 'no-readonly'])
def test_missing_confinement_or_cleanup_blocks_pair(setup_pair, fault):
    result, backend = run(setup_pair, fault)
    assert result.blocked and not result.tree_clean
    assert result.security_verdict is None and result.review_verdict is None
    assert backend.events[-2:] == [('stop', 'security'), ('stop', 'review')]
    assert setup_pair[1].usage(ROOT).pending == (0 if fault == 'no-readonly' else 1)


def test_mutation_restored_but_both_verdicts_discarded(setup_pair):
    repo = setup_pair[2]
    before = ecc._take_snapshot(repo)
    result, _ = run(setup_pair, 'mutate')
    assert result.blocked and not result.tree_clean
    assert result.security_verdict is None and result.review_verdict is None
    assert ecc._take_snapshot(repo) == before
    assert setup_pair[1].usage(ROOT).pending == 0


def test_partial_launch_keeps_reservations_and_stops_both(setup_pair):
    result, backend = run(setup_pair, 'partial-launch')
    assert result.blocked and setup_pair[1].usage(ROOT).pending == 2
    assert backend.events[-2:] == [('stop', 'security'), ('stop', 'review')]


@pytest.mark.parametrize('fault', ['cancel', 'cleanup-cancel'])
def test_cancellation_cleans_both(setup_pair, fault):
    config, store, repo, budget = setup_pair
    backend = Backend(store, fault, repo)
    with pytest.raises(KeyboardInterrupt):
        run_candidate_pair(repo, config, backend, task_budget=budget)
    assert backend.events[-2:] == [('stop', 'security'), ('stop', 'review')]
    assert store.usage(ROOT).pending >= 1


def test_deadline_prevents_preparation(setup_pair):
    result, backend = run(setup_pair, run_deadline=budgets.now() - 1)
    assert result.blocked and not backend.handles
    assert setup_pair[1].usage(ROOT).calls == 0


def test_wrong_issue_or_missing_budget_never_launches(setup_pair):
    config, store, repo, budget = setup_pair
    budget.row = 5
    backend = Backend(store)
    result = run_candidate_pair(repo, config, backend, task_budget=budget)
    assert result.blocked and not backend.handles
    origin_runtime.end()
    budget.row = 3
    result = run_candidate_pair(repo, config, backend, task_budget=budget)
    assert result.blocked and not backend.handles
    assert store.usage(ROOT).calls == 0


def test_remote_agent_never_launches(setup_pair, monkeypatch):
    monkeypatch.setenv('AGENT_RUNNER_URL', 'http://example.invalid')
    result, backend = run(setup_pair)
    assert result.blocked and not backend.handles


@pytest.mark.parametrize('fault,verdict', [('duplicate-pass', 'PASS'), ('conflicting', 'FAIL')])
def test_ambiguous_pass_never_overrides_fail(setup_pair, fault, verdict):
    result, _ = run(setup_pair, fault)
    assert bool(result.blocked) == (verdict == 'FAIL') and result.security_verdict == verdict
    assert setup_pair[1].usage(ROOT).calls == 2


class ProcessHandle(Handle):
    """Real benign subprocess, with synthetic read-only/cleanup evidence."""

    def start(self):
        super().start()
        self.proc = subprocess.Popen([sys.executable, '-c', 'print("VERDICT: PASS")'],
                                     stdout=subprocess.PIPE, text=True)

    def collect(self, deadline):
        assert all(hasattr(handle, 'proc') for handle in self.backend.handles)
        output, _ = self.proc.communicate(timeout=max(0.01, deadline - budgets.now()))
        evidence = AuditEvidence(self.request.phase, self.request.snapshot, self.proc.returncode,
                                 output, True, True, False)
        return AuditReceipt(self.request.job_id, self.request.model, 1, 0.01, evidence)

    def stop(self, deadline):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=max(0.01, deadline - budgets.now()))
        return self.proc.poll() is not None


class ProcessBackend(Backend):
    def prepare(self, request):
        handle = ProcessHandle(self, request)
        self.handles.append(handle)
        return handle


def test_launch_two_real_fixture_processes(setup_pair):
    config, store, repo, budget = setup_pair
    backend = ProcessBackend(store)
    result = run_candidate_pair(repo, config, backend, task_budget=budget)
    assert result.security_verdict == result.review_verdict == 'PASS'
    assert all(handle.proc.poll() == 0 for handle in backend.handles)
    assert store.usage(ROOT).calls == 2


def test_failed_second_reservation_never_launches(setup_pair, monkeypatch):
    reserve = origin_runtime.reserve_attempt
    calls = []

    def fail_second(attempt, timeout):
        calls.append(attempt)
        return reserve(attempt, timeout) if len(calls) == 1 else None

    monkeypatch.setattr(origin_runtime, 'reserve_attempt', fail_second)
    result, backend = run(setup_pair)
    assert result.blocked
    assert backend.events == [('stop', 'security'), ('stop', 'review')]
    assert setup_pair[1].usage(ROOT).pending == 0
    assert setup_pair[1].usage(ROOT).ai_ms == 0
    assert budgets.ledger_summary()['calls'] == 0


def test_task_deadline_caps_both_requests(setup_pair):
    budget = setup_pair[3]
    budget.total_sec = 5
    result, backend = run(setup_pair)
    assert not result.blocked
    assert all(h.request.deadline == budget.started + 5 for h in backend.handles)


def test_uncertain_stop_prevents_restoration(setup_pair, monkeypatch):
    original = ecc._take_snapshot(setup_pair[2])
    assert original is not None
    seen = []
    from opencode_pipeline import ecc_parallel_supervisor
    monkeypatch.setattr(ecc_parallel_supervisor, '_take_snapshot', lambda repo: seen.append(repo) or original)
    monkeypatch.setattr(ecc_parallel_supervisor, '_restore', lambda *args: pytest.fail('restoration unsafe'))
    result, _ = run(setup_pair, 'cleanup-error')
    assert result.blocked and not result.tree_clean
    assert len(seen) == 1


@pytest.mark.parametrize('fail_closed', [True, False])
def test_verified_infra_error_uses_v1_policy(setup_pair, fail_closed):
    setup_pair[0].ecc_reviews_fail_closed = fail_closed
    result, _ = run(setup_pair, 'infra-error')
    assert bool(result.blocked) == fail_closed and result.tree_clean
    assert result.security_done and result.security_verdict is None
    assert result.review_done == (not fail_closed)


@pytest.mark.parametrize('fail_closed', [True, False])
def test_preflight_unavailability_uses_v1_policy(setup_pair, fail_closed):
    config, store, repo, budget = setup_pair
    config.ecc_reviews_fail_closed = fail_closed

    class UnavailableBackend:
        def prepare(self, request):
            raise AuditUnavailable('fixture unavailable')

    result = run_candidate_pair(repo, config, UnavailableBackend(), task_budget=budget)
    assert bool(result.blocked) == fail_closed and result.tree_clean
    assert not result.security_done and not result.review_done
    assert store.usage(ROOT).calls == 0


def test_unknown_cleanup_remains_blocking_even_fail_open(setup_pair):
    setup_pair[0].ecc_reviews_fail_closed = False
    result, _ = run(setup_pair, 'unknown-cleanup')
    assert result.blocked and not result.tree_clean
