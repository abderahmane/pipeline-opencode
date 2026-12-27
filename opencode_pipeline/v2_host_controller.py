"""Host-owned worker lifecycle. Candidate only, no production dispatcher.

Each adapter is trusted host infrastructure, not agent code. Separate processes
may run separate controllers against the same Slots database; a ContextVar is
not an IPC protocol and must never be treated as one.
"""
from __future__ import annotations

import math
import socket
import time
from typing import Protocol

from .host_slots import AttemptBoundary, Gate, bound
from .multi_repo import Coordinator, Worker, validate_layout
from .parallel_slots import Attempt, Lease, SlotError
from .v2_host_ipc import HostProof, HostSession, channel


class WorkerHandle(Protocol):
    """Host adapter: prepare is inert, run/stop are bounded.

    run executes trusted orchestration in the current process. It may dispatch
    isolated children, but those children have no direct access to the ledger.
    stop must cover all descendants and uncertain launches, not just the CLI.
    """

    def prepare_attempt(self, attempt: Attempt) -> AttemptBoundary: ...
    def run(self, deadline: float) -> int: ...
    def stop(self, deadline: float) -> bool: ...


class WorkerBackend(Protocol):
    def prepare(self, worker: Worker, lease: Lease) -> WorkerHandle: ...


class HostController:
    def __init__(self, coordinator: Coordinator, backend: WorkerBackend) -> None:
        self.coordinator = coordinator
        self.backend = backend

    def run(self, lease: Lease, deadline: float) -> int:
        if not math.isfinite(deadline) or deadline <= time.monotonic():
            raise SlotError('échéance de run invalide')
        validate_layout(self.coordinator.workers, self.coordinator.slots.directory)
        workers = [worker for worker in self.coordinator.workers if worker.repo == lease.repo]
        if len(workers) != 1:
            raise SlotError('worker non identifié')
        handle = self.backend.prepare(workers[0], lease)
        if self.coordinator.claim(lease) != 'granted':
            raise SlotError('admission ou réservation refusée')
        gate = Gate(self.coordinator.slots, lease, handle.prepare_attempt, run_deadline=deadline)
        started = False
        qualified = False
        try:
            if time.monotonic() >= deadline:
                raise SlotError('échéance atteinte avant lancement')
            with bound(gate):
                started = True
                result = handle.run(deadline)
            if type(result) is not int or gate.poisoned or time.monotonic() > deadline:
                raise SlotError('run non qualifié ou hors délai')
            qualified = True
            return result
        finally:
            if started:
                try:
                    verified = handle.stop(time.monotonic() + 10.0) is True
                except Exception as exc:
                    raise SlotError('arrêt du worker non confirmé ; réservation conservée') from exc
            else:
                verified = True  # prepare is inert, no handoff occurred
            if not verified:
                raise SlotError('arrêt du worker non prouvé ; réservation conservée')
            # Refused by the store if any attempt is still active or queued.
            if qualified or not started:
                self.coordinator.slots.finish_run(lease, lambda _: True)


class IpcWorkerHandle(HostProof, Protocol):
    """Trusted host adapter for a separate supervisor process.

    start transfers ONLY the worker endpoint to a trusted Python supervisor;
    no agent or same-privilege untrusted process may access it. It must not
    retain a duplicate in the host. wait/stop and proof methods are bounded.
    """

    def start(self, endpoint: socket.socket, deadline: float) -> None: ...
    def wait(self, deadline: float) -> int: ...
    def stop(self, deadline: float) -> bool: ...


class IpcBackend(Protocol):
    def prepare_ipc(self, worker: Worker, lease: Lease) -> IpcWorkerHandle: ...


class IpcController:
    """Candidate handoff, no production launcher or configuration switch."""

    def __init__(self, coordinator: Coordinator, backend: IpcBackend, *, transport: str = 'auto') -> None:
        if transport not in ('auto', 'seqpacket', 'stream'):
            raise SlotError('transport IPC invalide')
        self.coordinator = coordinator
        self.backend = backend
        self.transport = transport

    def session(self, host: socket.socket, lease: Lease, handle: IpcWorkerHandle,
                deadline: float) -> HostSession:
        return HostSession(host, self.coordinator.slots, lease, handle, deadline)

    def run(self, lease: Lease, deadline: float) -> int:
        if not math.isfinite(deadline) or deadline <= time.monotonic():
            raise SlotError('échéance de run invalide')
        validate_layout(self.coordinator.workers, self.coordinator.slots.directory)
        workers = [worker for worker in self.coordinator.workers if worker.repo == lease.repo]
        if len(workers) != 1:
            raise SlotError('worker non identifié')
        handle = self.backend.prepare_ipc(workers[0], lease)  # inert
        if self.coordinator.claim(lease) != 'granted':
            raise SlotError('admission ou réservation refusée')
        started = False
        qualified = False
        try:
            host, endpoint = channel(self.transport)
            with host, endpoint:
                session = self.session(host, lease, handle, deadline)
                started = True  # BEFORE possible partial launch
                handle.start(endpoint, deadline)
                endpoint.close()  # host no longer holds the worker capability
                if not session.serve():
                    raise SlotError('session IPC non qualifiée ; réservation conservée')
                if time.monotonic() >= deadline:
                    raise SlotError('run IPC hors délai')
                result = handle.wait(deadline)
                if type(result) is not int or time.monotonic() > deadline:
                    raise SlotError('run IPC non qualifié ou hors délai')
                qualified = True
                return result
        finally:
            if started:
                try:
                    verified = handle.stop(time.monotonic() + 10.0) is True
                except Exception as exc:
                    raise SlotError('arrêt IPC non confirmé ; réservation conservée') from exc
                if not verified:
                    raise SlotError('arrêt IPC non prouvé ; réservation conservée')
            # A broken session is not recoverable by reconnecting even if the
            # worker was stopped. An operator reconciles durable tickets.
            if qualified or not started:
                self.coordinator.slots.finish_run(lease, lambda _: True)
