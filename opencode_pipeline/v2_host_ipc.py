"""Private Unix IPC for TRUSTED Python supervisors, not for agents.

No listener, pathname, shared database, credentials in environment or worker
assertion of termination. The inherited endpoint is a capability. A host
adapter must register/revoke each invocation and independently prove cleanup;
this module does not implement that containment adapter. Candidate only.
"""
from __future__ import annotations

import errno
import json
import math
import os
import re
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Protocol

from .host_slots import AttemptBoundary, Gate, bound
from .parallel_slots import Attempt, Lease, SlotError, Slots

_MAX_PACKET = 4096
_MAX_REQUESTS = 100_000
_RPC_TIMEOUT = 5.0
_CLEANUP_SEC = 10.0
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


class HostProof(Protocol):
    def register(self, attempt: Attempt, deadline: float) -> None:
        """Register a unique inert invocation boundary before authorization.

        Must be bounded. The host owns its mapping, not the worker.
        """
        ...

    def revoke_and_verify(self, attempt: Attempt, deadline: float) -> bool:
        """Revoke future launches and prove all descendants stopped, on host.

        Must be bounded and independently observe the invocation boundary.
        Never accept a worker receipt or CLI return code as proof.
        """
        ...


def channel(transport: str = 'auto') -> tuple[socket.socket, socket.socket]:
    """Private inherited endpoint: SEQPACKET preferred; framed stream fallback.

    No listener or peer identity claim. The launcher still owns isolation,
    descriptor access and independent cleanup proof. Unsupported capabilities
    fail closed. Explicit seqpacket never falls back.
    """
    if transport not in ('auto', 'seqpacket', 'stream'):
        raise SlotError('transport IPC invalide')
    if not hasattr(socket.socket, 'recvmsg') or not hasattr(socket, 'AF_UNIX'):
        raise SlotError('transport IPC Unix avec recvmsg requis')
    seqpacket = getattr(socket, 'SOCK_SEQPACKET', None)
    if transport != 'stream' and seqpacket is not None:
        try:
            return socket.socketpair(socket.AF_UNIX, seqpacket)
        except OSError as exc:
            if transport != 'auto' or exc.errno not in (
                    errno.EPROTONOSUPPORT, errno.ESOCKTNOSUPPORT, errno.EOPNOTSUPP,
                    errno.EAFNOSUPPORT, errno.EPROTOTYPE):
                raise
    if transport == 'seqpacket':
        raise SlotError('transport SEQPACKET indisponible')
    return socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)


def _check_socket(sock: socket.socket) -> None:
    if (sock.family != socket.AF_UNIX or not hasattr(sock, 'recvmsg')
            or sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) not in
            (socket.SOCK_STREAM, getattr(socket, 'SOCK_SEQPACKET', -1))):
        raise SlotError('canal privé invalide')
    os.set_inheritable(sock.fileno(), False)


def _stream(sock: socket.socket) -> bool:
    return sock.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM


def _read_chunk(sock: socket.socket, size: int) -> bytes:
    # No ancillary descriptors accepted, including truncated SCM_RIGHTS.
    raw, ancillary, flags, _ = sock.recvmsg(size, 0)
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or ancillary:
        raise SlotError('paquet IPC tronqué ou auxiliaire')
    return raw


def _read_exact(sock: socket.socket, size: int, deadline: float, *, allow_eof: bool = False) -> bytes:
    result = bytearray()
    while len(result) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SlotError('échéance IPC atteinte')
        sock.settimeout(remaining)
        chunk = _read_chunk(sock, size - len(result))
        if not chunk:
            if allow_eof and not result:
                return b''
            raise SlotError('trame IPC incomplète')
        result.extend(chunk)
    return bytes(result)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise SlotError('champ IPC répété')
        result[key] = value
    return result


def _recv(sock: socket.socket) -> dict[str, object] | None:
    if _stream(sock):
        timeout = sock.gettimeout()
        deadline = time.monotonic() + (timeout if timeout is not None else _RPC_TIMEOUT)
        try:
            header = _read_exact(sock, 4, deadline, allow_eof=True)
            if not header:
                return None
            size = int.from_bytes(header, 'big')
            if not 0 < size <= _MAX_PACKET:
                raise SlotError('longueur IPC invalide')
            raw = _read_exact(sock, size, deadline)
        finally:
            sock.settimeout(timeout)
    else:
        raw = _read_chunk(sock, _MAX_PACKET)
        if not raw:
            return None
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise SlotError('JSON IPC invalide') from exc
    if not isinstance(value, dict):
        raise SlotError('objet IPC requis')
    return value


def _send(sock: socket.socket, value: dict[str, object]) -> None:
    raw = json.dumps(value, separators=(',', ':'), allow_nan=False).encode('utf-8')
    if len(raw) > _MAX_PACKET:
        raise SlotError('envoi IPC incomplet')
    if _stream(sock):
        sock.sendall(len(raw).to_bytes(4, 'big') + raw)
    elif sock.send(raw) != len(raw):
        raise SlotError('envoi IPC incomplet')


def _valid_id(value: object) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise SlotError('identifiant IPC invalide')
    return value


def _envelope(value: dict[str, object], seq: int) -> None:
    if (type(value.get('v')) is not int or value['v'] != 1
            or type(value.get('seq')) is not int or value['seq'] != seq):
        raise SlotError('version ou séquence IPC invalide')


class HostSession:
    """One channel, one already admitted lease, one session, no reconnect.

    The launcher retains responsibility for run admission, exclusive ownership
    of the endpoint, worker stop and final lease release. EOF never refunds
    active or queued tickets. On an uncertain response the durable registry
    is authoritative; no retry with a fresh capability is permitted.
    """

    def __init__(self, sock: socket.socket, slots: Slots, lease: Lease,
                 proof: HostProof, deadline: float) -> None:
        _check_socket(sock)
        if not math.isfinite(deadline) or deadline <= time.monotonic():
            raise SlotError('échéance IPC invalide')
        self.sock = sock
        self.slots = slots
        self.lease = lease
        self.proof = proof
        self.deadline = deadline
        self.outstanding: dict[str, str] = {}
        self.used = False

    def _dispatch(self, value: dict[str, object]) -> str:
        op = value.get('op')
        if not isinstance(op, str) or op not in ('reserve', 'pair', 'cancel', 'finish'):
            raise SlotError('opération IPC interdite')
        if set(value) != {'v', 'seq', 'op', 'ids'}:
            raise SlotError('champs IPC interdits')
        raw = value['ids']
        if not isinstance(raw, list) or len(raw) != (2 if op == 'pair' else 1):
            raise SlotError('nombre d’identifiants IPC invalide')
        ids = [_valid_id(item) for item in raw]
        first = ids[0]
        attempt = Attempt(self.lease.run_id, first)
        if op in ('reserve', 'pair'):
            if time.monotonic() >= self.deadline:
                raise SlotError('échéance de run atteinte')
            if op == 'pair':
                if self.outstanding or ids[0] == ids[1]:
                    raise SlotError('paire IPC incompatible')
                pair = (attempt, Attempt(self.lease.run_id, ids[1]))
                self.slots.request_pair(pair)
                # Failure after durable reservation is uncertain: retain both.
                for item in pair:
                    self.outstanding[item.attempt_id] = 'active'
                    self.proof.register(item, self.deadline)
                if time.monotonic() >= self.deadline:
                    raise SlotError('autorisation hors délai')
                return 'ok'
            if self.outstanding and self.outstanding.get(first) != 'queued':
                raise SlotError('tentative IPC concurrente ou rejouée')
            result = self.slots.request(attempt)
            if result in ('queued', 'granted'):
                self.outstanding[first] = 'active' if result == 'granted' else 'queued'
            elif result != 'deferred':
                raise SlotError('tentative déjà enregistrée')
            if result == 'granted':
                self.proof.register(attempt, self.deadline)
                if time.monotonic() >= self.deadline:
                    raise SlotError('autorisation hors délai')
            return result
        if op == 'cancel':
            if self.outstanding.get(first) != 'queued':
                raise SlotError('annulation IPC non autorisée')
            self.slots.cancel_queued(attempt)
        else:
            if self.outstanding.get(first) != 'active':
                raise SlotError('tentative IPC non autorisée')
            deadline = min(self.deadline + _CLEANUP_SEC, time.monotonic() + _CLEANUP_SEC)
            if deadline <= time.monotonic():
                raise SlotError('échéance de nettoyage atteinte')
            # Verify outside the SQLite transaction; the host adapter must
            # revoke launches before returning proof. No worker bool crosses IPC.
            if (self.proof.revoke_and_verify(attempt, deadline) is not True
                    or time.monotonic() > deadline):
                raise SlotError('arrêt non prouvé ; jeton conservé')
            self.slots.finish_attempt(attempt, lambda _: True)
        del self.outstanding[first]
        return 'ok'

    def serve(self) -> bool:
        """False on transport/protocol/proof failure or unresolved tickets."""
        if self.used:
            raise SlotError('session IPC déjà utilisée')
        self.used = True
        try:
            for seq in range(1, _MAX_REQUESTS + 1):
                remaining = self.deadline + _CLEANUP_SEC - time.monotonic()
                if remaining <= 0:
                    return False
                # Idle workers may run for minutes; cap by whole run deadline,
                # not the per-RPC timeout used by the client.
                self.sock.settimeout(remaining)
                value = _recv(self.sock)
                if value is None:
                    return not self.outstanding
                _envelope(value, seq)
                result = self._dispatch(value)
                self.sock.settimeout(min(_RPC_TIMEOUT, max(.001, self.deadline + _CLEANUP_SEC - time.monotonic())))
                _send(self.sock, {'v': 1, 'seq': seq, 'result': result})
        except Exception:
            # Never transmit raw exceptions, paths, database details or secrets.
            return False
        finally:
            self.sock.close()
        return False


class RemoteSlots:
    """Worker-side structural AttemptStore; no database path or host proof."""

    def __init__(self, sock: socket.socket, lease: Lease) -> None:
        _check_socket(sock)
        self.sock = sock
        self.lease = lease
        self.seq = 0
        self.failed = False
        self._lock = threading.Lock()

    def close(self) -> None:
        self.failed = True
        self.sock.close()

    def _call(self, op: str, attempts: tuple[Attempt, ...], allowed: tuple[str, ...], *, timeout: float | None = None) -> str:
        if not self._lock.acquire(blocking=False):
            raise SlotError('appel IPC concurrent interdit')
        try:
            return self._exchange(op, attempts, allowed, timeout=timeout)
        finally:
            self._lock.release()

    def _exchange(self, op: str, attempts: tuple[Attempt, ...], allowed: tuple[str, ...], *, timeout: float | None = None) -> str:
        if self.failed or self.seq >= _MAX_REQUESTS:
            raise SlotError('canal IPC inutilisable')
        if any(item.run_id != self.lease.run_id for item in attempts):
            raise SlotError('run IPC étranger')
        ids = [_valid_id(item.attempt_id) for item in attempts]
        self.seq += 1
        try:
            self.sock.settimeout(timeout if timeout is not None else
                                 _RPC_TIMEOUT + (_CLEANUP_SEC if op == 'finish' else 0.0))
            _send(self.sock, {'v': 1, 'seq': self.seq, 'op': op, 'ids': ids})
            value = _recv(self.sock)
            if value is None:
                raise SlotError('réponse IPC absente')
            _envelope(value, self.seq)
            result = value.get('result')
            if set(value) != {'v', 'seq', 'result'} or not isinstance(result, str) or result not in allowed:
                raise SlotError('réponse IPC invalide')
            return result
        except BaseException as exc:
            self.close()
            if not isinstance(exc, Exception):
                raise
            raise SlotError('IPC interrompu ; état réservé à réconcilier sur l’hôte') from exc

    def request(self, attempt: Attempt) -> str:
        return self._call('reserve', (attempt,), ('granted', 'queued', 'deferred'))

    def request_pair(self, pair: tuple[Attempt, Attempt]) -> None:
        self._call('pair', pair, ('ok',))

    def cancel_queued(self, attempt: Attempt) -> None:
        self._call('cancel', (attempt,), ('ok',))

    def finish_attempt(self, attempt: Attempt, verified_stopped: Callable[[Attempt], bool]) -> None:
        # A local refusal is sufficient to stop; a local True is NOT proof.
        if verified_stopped(attempt) is not True:
            self.close()
            raise SlotError('arrêt local incertain ; jeton conservé')
        self._call('finish', (attempt,), ('ok',))


@contextmanager
def worker_gate(fd: int, lease: Lease, prepare: Callable[[Attempt], AttemptBoundary], *,
                deadline: float) -> Iterator[Gate]:
    """Trusted worker bootstrap, before any agent launch (no env auto-binding).

    Takes ownership of the inherited descriptor. The launcher must isolate it
    from agents; CLOEXEC only addresses normal exec inheritance.
    """
    sock = socket.socket(fileno=fd)
    try:
        proxy = RemoteSlots(sock, lease)
        gate = Gate(proxy, lease, prepare, run_deadline=deadline)
        with bound(gate):
            yield gate
        if gate.poisoned or proxy.failed:
            raise SlotError('worker IPC non qualifié')
    finally:
        sock.close()
