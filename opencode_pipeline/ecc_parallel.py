"""Candidate decision boundary for V2-L11A; not connected to production.

Only a trusted supervisor may produce AuditEvidence. Agent stdout is data,
never proof of confinement, tree identity, cleanup or accounting. No executor
is registered until the Docker/cgroup and benchmark prerequisites are met.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from .config import Config
from .ecc import (
    EccOutcome,
    _apply_review_result,
    _apply_security_result,
    _GuardedRun,
    _parse_verdict,
    _Snapshot,
)

Phase = Literal['security', 'review']
Status = Literal['pass', 'verdict_fail', 'erreur', 'incertain']


@dataclass(frozen=True)
class AuditEvidence:
    phase: Phase
    snapshot: _Snapshot
    exit_code: int
    output: str
    readonly_verified: bool
    processes_stopped: bool
    mutated: bool

    def status(self, expected: _Snapshot) -> Status:
        if (self.snapshot != expected or self.readonly_verified is not True
                or self.processes_stopped is not True or self.mutated is not False):
            return 'incertain'
        if self.exit_code != 0:
            return 'erreur'
        verdict = _parse_verdict(self.output)
        if verdict == 'FAIL':
            return 'verdict_fail'
        return 'pass' if verdict == 'PASS' else 'erreur'


class AuditExecutor(Protocol):
    """Future trusted executor, independent of the V1/V2 provider.

    The absolute deadline includes retries. The executor must separately prove
    confinement, cleanup and record attempts in the supervisor's existing
    authoritative registry. No implementation/activation is provided here.
    """

    def execute(self, snapshot: _Snapshot, phase: Phase, deadline_monotonic: float) -> AuditEvidence: ...


def reduce_parallel_results(config: Config, repo_name: str, before: _Snapshot,
                            after: _Snapshot | None, security: AuditEvidence,
                            review: AuditEvidence) -> EccOutcome:
    """Fold the two audit results through the same decision rules as ECC V1.

    A mutation or any missing proof invalidates BOTH verdicts regardless of
    the historical informational flags. An early security block ignores the
    review verdict (D9), not the separately measured review consumption.
    Commit message generation belongs to the caller after this boundary.
    """
    outcome = EccOutcome()
    if (not config.ecc_enabled or not config.ecc_security_review_enabled
            or not config.ecc_code_review_enabled):
        raise ValueError('les deux audits ECC doivent être activés')
    if (after != before or security.phase != 'security' or review.phase != 'review'
            or security.status(before) == 'incertain' or review.status(before) == 'incertain'):
        outcome.tree_clean = False
        outcome.blocked = 'preuve de confinement ou intégrité des audits ECC parallèles non vérifiée'
        outcome.notes.append('Audits ECC parallèles : verdicts invalidés, aucune publication autorisée.')
        return outcome
    _apply_security_result(outcome, _GuardedRun(security.exit_code, security.output, False, True), config, repo_name)
    if not outcome.blocked and outcome.tree_clean:
        _apply_review_result(outcome, _GuardedRun(review.exit_code, review.output, False, True), config, repo_name)
    return outcome
