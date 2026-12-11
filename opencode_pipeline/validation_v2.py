"""Offline/pilot candidate validation. No runtime launch or publication.

All callbacks belong to a TRUSTED external supervisor, not an agent. In
particular snapshot must capture the full tested bytes, stage/diff, and
redact the diff; executor must establish actual child quiescence and return
normalized authenticated events; tests must run independently of the agent.
This is deliberately not connected to the V1 runner or a production gate.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .ecc_v2 import parse_response
from .native_v2 import (
    DEVELOPER,
    NativeRequest,
    SessionEvidence,
    prepare_native,
    verified_child,
)
from .v2_budget import Budget


@dataclass(frozen=True)
class Snapshot:
    tree: str
    diff: str

    def __post_init__(self) -> None:
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.tree) or not self.diff.strip():
            raise ValueError("snapshot incomplet")


@dataclass(frozen=True)
class Execution:
    root: str
    sessions: tuple[SessionEvidence, ...]
    exit_code: int
    stream_complete: bool
    quiescent: bool


@dataclass(frozen=True)
class Validation:
    accepted: bool
    reason: str
    tree: str | None
    corrections: int
    tests: int
    reviews: int


def validate_candidate(*, snapshot: Callable[[], Snapshot], tests: Callable[[], int],
                       execute: Callable[[NativeRequest], Execution], budget: Budget,
                       env: Mapping[str, str], max_corrections: int = 2) -> Validation:
    """Verify a prepared candidate with a bounded repair loop, never publish.

    A mutation invalidates all prior test/review results. An incomplete child,
    unknown verdict, transport ambiguity or active request aborts rather than
    automatically retrying. A known test failure or explicit FAIL may trigger
    correction; all tests/reviews restart on a fresh snapshot. Seal the run
    after any exit. A positive result is *pilot* evidence, not release approval.
    """
    if type(max_corrections) is not int or not 0 <= max_corrections <= 2:
        raise ValueError("maximum deux corrections pilotes")
    corrections = test_count = review_count = 0
    current: Snapshot | None = None
    seen_sessions: set[str] = set()

    def result(ok: bool, reason: str) -> Validation:
        return Validation(ok, reason, current.tree if ok and current else None,
                          corrections, test_count, review_count)

    def idle() -> bool:
        state = budget.summary()
        return not state['cancelled'] and not state['expired'] and state['active'] == 0

    def run(phase: str, prompt: str, diff: str) -> str | None:
        if not idle():
            return None
        before = budget.summary()['ok_by_role']
        request = prepare_native(phase, prompt, env, staged_diff=diff)
        evidence = execute(request)
        after = budget.summary()
        role = 'developer' if request.child == DEVELOPER else 'auditor'
        ids = {s.session_id for s in evidence.sessions}
        if (evidence.quiescent is not True or not idle() or ids & seen_sessions
                or any(after['ok_by_role'][r] <= before[r] for r in ('orchestrator', role))):
            return None
        text = verified_child(request, evidence.root, evidence.sessions,
                              exit_code=evidence.exit_code, stream_complete=evidence.stream_complete)
        if text is not None:
            seen_sessions.update(ids)
        return text

    try:
        while True:
            if not idle():
                return result(False, "budget actif ou annulé")
            current = snapshot()
            test_count += 1
            code = tests()
            if snapshot() != current or not idle():
                return result(False, "arbre modifié pendant les tests ou budget non quiescent")
            if type(code) is not int or code not in (0, 1):
                return result(False, "tests interrompus ou infrastructure invalide")
            repair = "Corrige les échecs des tests indépendants." if code else None
            phase = 'build-fix'
            if code == 0:
                for review in ('code-review', 'security'):
                    review_count += 1
                    text = run(review, "Vérifie le snapshot courant.", current.diff)
                    if snapshot() != current or not idle():
                        return result(False, "arbre modifié pendant la revue ou budget non quiescent")
                    verdict = parse_response(review, 0, text) if text is not None else None
                    if verdict not in ('PASS', 'FAIL'):
                        return result(False, "preuve de revue incomplète")
                    if verdict == 'FAIL':
                        repair = text
                        phase = 'review-fix'
                        break
                if repair is None:
                    if snapshot() != current or not idle():
                        return result(False, "snapshot final invalide")
                    return result(True, "validation pilote réussie; publication interdite")
            if corrections >= max_corrections:
                return result(False, "limite de corrections atteinte")
            if repair is None:
                return result(False, "instruction de correction absente")
            corrections += 1
            if run(phase, repair, current.diff) is None:
                return result(False, "correction non prouvée")
            if snapshot() == current:
                return result(False, "correction sans changement")
    except (OSError, ValueError, RuntimeError) as exc:
        return result(False, f"superviseur en échec: {type(exc).__name__}")
    finally:
        budget.cancel()
