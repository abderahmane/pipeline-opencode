"""V2-L11A candidate coordinator. No production entry point or agent backend.

All accounting is in the parent. The adapter is trusted infrastructure, not
agent code; its receipts require out-of-band confinement and cleanup evidence.
The coordinator never interprets stdout as such evidence. One attempt per audit
(the historical ECC default); automatic retries/fallbacks are not permitted.
"""
from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from . import agent_runner, budgets, host_slots, origin_runtime
from .config import Config
from .ecc import (
    ECC_REVIEW_COMMAND,
    ECC_SECURITY_COMMAND,
    REVIEW_PROMPT,
    SECURITY_PROMPT,
    EccOutcome,
    _apply_review_result,
    _apply_security_result,
    _restore,
    _Snapshot,
    _take_snapshot,
    ecc_model_for,
)
from .ecc_parallel import AuditEvidence, Phase, reduce_parallel_results
from .parallel_slots import Attempt

_CLEANUP_SEC = 10.0
_MAX_OUTPUT_BYTES = 256 * 1024


@dataclass(frozen=True)
class AuditRequest:
    job_id: str
    phase: Phase
    snapshot: _Snapshot
    model: str
    prompt: str
    command: str | None
    deadline: float


@dataclass(frozen=True)
class AuditReceipt:
    job_id: str
    model: str
    attempts: int
    duration_sec: float
    evidence: AuditEvidence


class AuditHandle(Protocol):
    """Trusted adapter: start nonblocking, collect and stop bounded by deadlines.

    stop must also work after partial launch, be idempotent and return True
    only if all descendants have stopped. No shared mutable workspace, parent
    ledger, or untrusted output as proof. collect returns None at deadline.
    """

    def start(self) -> None: ...
    def collect(self, deadline: float) -> AuditReceipt | None: ...
    def stop(self, deadline: float) -> bool: ...


class AuditBackend(Protocol):
    def prepare(self, request: AuditRequest) -> AuditHandle:
        """Prepare a private read-only snapshot; do not start any process."""
        ...


def _blocked() -> EccOutcome:
    return EccOutcome(tree_clean=False, blocked='audits parallèles : preuve ou budget non vérifié',
                      notes=['Audits ECC parallèles : aucune publication autorisée.'])


def _receipt_ok(receipt: AuditReceipt, request: AuditRequest, maximum: float) -> bool:
    return (receipt.job_id == request.job_id and receipt.model == request.model
            and type(receipt.attempts) is int and receipt.attempts == 1
            and math.isfinite(receipt.duration_sec) and 0 <= receipt.duration_sec <= maximum
            and receipt.evidence.phase == request.phase and receipt.evidence.snapshot == request.snapshot
            and type(receipt.evidence.exit_code) is int
            and len(receipt.evidence.output.encode('utf-8')) <= _MAX_OUTPUT_BYTES)


class AuditUnavailable(RuntimeError):
    """Trusted inert preparation explicitly reports unavailability, not uncertainty."""


def _unavailable(config: Config, repo_name: str) -> EccOutcome:
    # No attempt launched; use the same absence handling as sequential ECC.
    outcome = EccOutcome(notes=['Audits ECC parallèles indisponibles avant lancement.'])
    _apply_security_result(outcome, None, config, repo_name)
    if not outcome.blocked:
        _apply_review_result(outcome, None, config, repo_name)
    return outcome


def run_candidate_pair(repo_dir: Path, config: Config, backend: AuditBackend, *,
                       task_budget: budgets.TaskBudget, run_deadline: float | None = None) -> EccOutcome:
    """Candidate pair only, intentionally not called by run_ecc_checks.

    Launch both before collecting either. Parent reservations happen before
    launch; unknown receipts remain pending (no guessed charge or refund).
    No automatic fallback to a sequential run, which could double spending.
    """
    observation = origin_runtime.summary()
    if (not config.ecc_enabled or not config.ecc_security_review_enabled
            or not config.ecc_code_review_enabled or agent_runner.agent_url() or observation is None
            or observation.get('complete') is not True or budgets.ledger_summary() is None):
        return _blocked()
    chain = observation.get('chain')
    if not isinstance(chain, list) or not chain or chain[-1] != task_budget.row:
        return _blocked()
    gate = host_slots.current()
    start = budgets.now()
    deadline = start + config.ecc_secondary_timeout_sec
    if gate is not None and gate.run_deadline is not None:
        if not math.isfinite(gate.run_deadline):
            return _blocked()
        deadline = min(deadline, gate.run_deadline)
    if run_deadline is not None:
        if not math.isfinite(run_deadline):
            return _blocked()
        deadline = min(deadline, run_deadline)
    if task_budget.total_sec is not None:
        task_deadline = task_budget.started + task_budget.total_sec
        if not math.isfinite(task_deadline):
            return _blocked()
        deadline = min(deadline, task_deadline)
    if not math.isfinite(deadline) or deadline <= start:
        return _blocked()
    before = _take_snapshot(repo_dir)
    if before is None:
        return _blocked()
    pair: tuple[Phase, Phase] = ('security', 'review')
    requests = {
        phase: AuditRequest(uuid.uuid4().hex, phase, before, ecc_model_for(config, phase),
                            SECURITY_PROMPT if phase == 'security' else REVIEW_PROMPT,
                            (ECC_SECURITY_COMMAND if phase == 'security' else ECC_REVIEW_COMMAND)
                            if config.ecc_invoke_commands else None, deadline)
        for phase in pair
    }
    global_slots: dict[Phase, Attempt] = {}
    handles: dict[Phase, AuditHandle] = {}
    reservations: dict[Phase, str] = {}
    launched: set[Phase] = set()
    maximums: dict[Phase, float] = {}
    receipts: dict[Phase, AuditReceipt] = {}
    stopped: dict[Phase, bool] = {}
    failed = False
    unavailable = False
    try:
        for phase in pair:
            handles[phase] = backend.prepare(requests[phase])
        if handles['security'] is handles['review']:
            failed = True
        else:
            for phase in pair:
                remaining = deadline - budgets.now()
                if remaining <= 0:
                    failed = True
                    break
                event = origin_runtime.tagged('other', origin_runtime.reserve_attempt, 1, remaining)
                if event is None:
                    failed = True
                    break
                reservations[phase] = event
                maximums[phase] = remaining
            if not failed and gate is not None:
                # All or nothing: neither worker starts if two tokens are unavailable.
                global_slots = dict(zip(pair, gate.reserve_pair(), strict=True))
            if not failed:
                for phase in pair:
                    if budgets.now() >= deadline:
                        failed = True
                        break
                    # Mark BEFORE start: exceptions can hide a partial launch.
                    launched.add(phase)
                    handles[phase].start()
            if not failed:
                for phase in pair:
                    receipt = handles[phase].collect(deadline)
                    if receipt is None or not _receipt_ok(receipt, requests[phase], maximums[phase]):
                        failed = True
                        continue
                    receipts[phase] = receipt
                    if budgets.now() > deadline:
                        failed = True
    except AuditUnavailable:
        unavailable = not launched and not reservations and not global_slots
        failed = True
    except Exception:
        failed = True
    finally:
        # Also runs on KeyboardInterrupt/SystemExit; do not suppress cancellation.
        # Both handles get a cleanup attempt even if the first cleanup fails.
        cleanup_deadline = budgets.now() + _CLEANUP_SEC
        interruption: BaseException | None = None
        for phase, handle in handles.items():
            try:
                stopped[phase] = handle.stop(cleanup_deadline) is True
            except BaseException as exc:
                stopped[phase] = False
                if not isinstance(exc, Exception):
                    interruption = exc
        if gate is not None:
            for phase, attempt in global_slots.items():
                try:
                    gate.finish(attempt, verified=stopped.get(phase) is True)
                except BaseException as exc:
                    failed = True
                    if not isinstance(exc, Exception):
                        interruption = exc
        for phase, event in reservations.items():
            if phase not in launched:
                origin_runtime.settle_attempt(event, 0.0)
            elif phase in receipts and stopped.get(phase) is True:
                receipt = receipts[phase]
                if receipt.evidence.processes_stopped is True:
                    origin_runtime.settle_attempt(event, receipt.duration_sec)
                    budgets.record_ai_call(phase, receipt.model, receipt.duration_sec,
                                           receipt.evidence.exit_code, repo=repo_dir.name)
                    task_budget.record_call(receipt.duration_sec)
        if interruption is not None:
            raise interruption
    if any(value is not True for value in stopped.values()):
        return _blocked()  # Never touch/restore a tree with an unconfirmed survivor.
    after = _take_snapshot(repo_dir)
    if after != before:
        _restore(repo_dir, before)
        return _blocked()  # Restored or not, neither verdict is reusable.
    final_observation = origin_runtime.summary()
    if (unavailable and final_observation is not None
            and final_observation.get('complete') is True):
        return _unavailable(config, repo_dir.name)
    if (failed or len(receipts) != 2 or final_observation is None
            or final_observation.get('complete') is not True):
        return _blocked()
    return reduce_parallel_results(config, repo_dir.name, before, after,
                                   receipts['security'].evidence, receipts['review'].evidence)
