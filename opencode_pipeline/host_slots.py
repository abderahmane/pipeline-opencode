"""Host-side candidate admission/attempt gates. No production entry point.

The database and boundary factory belong to the trusted host, never to agent
code. A worker result or an HTTP response is NOT a termination proof.
"""
from __future__ import annotations

import math
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol, TypeVar

from .parallel_slots import Attempt, Lease, SlotError

T = TypeVar('T')


class AttemptBoundary(Protocol):
    """Trusted adapter. prepare is inert; invoke establishes containment.

    stop must verify the entire invocation (including an uncertain launch),
    not merely the CLI/HTTP request. Both operations must honour the deadline.
    """

    def invoke(self, call: Callable[[], T], deadline: float) -> T: ...
    def stop(self, deadline: float) -> bool: ...


class AttemptStore(Protocol):
    """Local ledger or private IPC proxy; only host may attest termination."""

    def request(self, attempt: Attempt) -> str: ...
    def request_pair(self, pair: tuple[Attempt, Attempt]) -> None: ...
    def cancel_queued(self, attempt: Attempt) -> None: ...
    def finish_attempt(self, attempt: Attempt, verified_stopped: Callable[[Attempt], bool]) -> None: ...


class Dispatcher(Protocol):
    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]: ...


class Gate:
    def __init__(self, slots: AttemptStore, lease: Lease,
                 prepare: Callable[[Attempt], AttemptBoundary], *, run_deadline: float | None = None, dispatcher: Dispatcher | None = None) -> None:
        self.slots = slots
        self.lease = lease
        self.prepare = prepare
        self.poisoned = False
        self.run_deadline = run_deadline
        self.dispatcher = dispatcher

    def new_attempt(self) -> Attempt:
        return Attempt(self.lease.run_id, uuid.uuid4().hex)

    def reserve(self, attempt: Attempt, deadline: float) -> None:
        if self.poisoned or attempt.run_id != self.lease.run_id:
            raise SlotError('contrôleur non utilisable')
        queued = False
        try:
            while time.monotonic() < deadline:
                result = self.slots.request(attempt)
                if result == 'granted':
                    # No external operation before returning this authorization.
                    return
                if result == 'queued':
                    queued = True
                elif result == 'duplicate':
                    raise SlotError('tentative déjà autorisée')
                elif result != 'deferred':
                    raise SlotError('réponse du registre inconnue')
                time.sleep(min(0.05, max(0., deadline - time.monotonic())))
            raise SlotError('échéance atteinte avant autorisation IA')
        except BaseException:
            if queued:
                # A queued ticket cannot be launched or refunded as active.
                self.slots.cancel_queued(attempt)
            raise

    def finish(self, attempt: Attempt, *, verified: bool) -> None:
        if verified is not True:
            self.poisoned = True
            raise SlotError('arrêt non prouvé ; jeton conservé')
        try:
            self.slots.finish_attempt(attempt, lambda _: True)
        except BaseException:
            self.poisoned = True
            raise

    def run(self, call: Callable[[float], T], timeout: float) -> T:
        if not math.isfinite(timeout) or timeout <= 0 or self.poisoned:
            raise SlotError('délai ou contrôleur invalide')
        deadline = time.monotonic() + timeout
        if self.run_deadline is not None:
            if not math.isfinite(self.run_deadline):
                raise SlotError('échéance globale invalide')
            deadline = min(deadline, self.run_deadline)
        attempt = self.new_attempt()
        boundary = self.prepare(attempt)  # no external process yet
        self.reserve(attempt, deadline)
        invoked = False
        try:
            if time.monotonic() >= deadline:
                raise SlotError('échéance atteinte avant lancement')
            invoked = True  # mark BEFORE invoking; a partial launch is possible
            called = False

            def once() -> T:
                nonlocal called
                remaining = deadline - time.monotonic()
                if called or remaining <= 0:
                    self.poisoned = True
                    raise SlotError('tentative répétée ou hors délai')
                called = True
                return call(remaining)

            result = boundary.invoke(once, deadline)
            if not called or self.poisoned or time.monotonic() > deadline:
                raise SlotError('tentative non confirmée ou hors délai')
            return result
        finally:
            if invoked:
                try:
                    verified = boundary.stop(time.monotonic() + 10.0) is True
                except Exception as exc:
                    self.poisoned = True
                    raise SlotError('nettoyage non confirmé ; jeton conservé') from exc
                except BaseException:
                    self.poisoned = True
                    raise
                self.finish(attempt, verified=verified)
            else:
                self.finish(attempt, verified=True)

    def reserve_pair(self) -> tuple[Attempt, Attempt]:
        if (self.poisoned or (self.run_deadline is not None
                and (not math.isfinite(self.run_deadline) or time.monotonic() >= self.run_deadline))):
            raise SlotError('contrôleur non utilisable')
        pair = (self.new_attempt(), self.new_attempt())
        self.slots.request_pair(pair)
        return pair


_CURRENT: ContextVar[Gate | None] = ContextVar('host_slot_gate', default=None)


def current() -> Gate | None:
    return _CURRENT.get()


@contextmanager
def bound(gate: Gate) -> Iterator[None]:
    if current() is not None:
        raise SlotError('contrôleur déjà lié')
    token = _CURRENT.set(gate)
    try:
        yield
    finally:
        _CURRENT.reset(token)
