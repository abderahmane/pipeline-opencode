from __future__ import annotations

import array
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from opencode_pipeline import opencode_runner
from opencode_pipeline import v2_host_ipc as host_ipc
from opencode_pipeline.host_slots import Gate, bound
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)

A = Lease('a', 'backend', 1)
B = Lease('b', 'flutter', 2)


class Proof:
    """Synthetic host witness, not evidence of real OpenCode confinement."""

    def __init__(self, ok=True):
        self.registered = []
        self.revoked = []
        self.ok = ok

    def register(self, attempt, deadline):
        assert deadline > time.monotonic()
        self.registered.append(attempt)

    def revoke_and_verify(self, attempt, deadline):
        assert deadline > time.monotonic()
        assert attempt in self.registered
        self.revoked.append(attempt)
        return self.ok


class Boundary:
    def invoke(self, call, deadline):
        return call()

    def stop(self, deadline):
        return True


@pytest.fixture
def store(tmp_path):
    path = tmp_path / 'ledger'
    path.mkdir(mode=0o700)
    result = Slots(path, SlotPolicy('fixture', ('backend', 'flutter'), 2, 2))
    result.initialize()
    assert result.claim(A) == result.claim(B) == 'granted'
    return result


def make_session(store, proof, lease=A, duration=5):
    host, worker = host_ipc.channel()
    session = host_ipc.HostSession(host, store, lease, proof, time.monotonic() + duration)
    return session, worker


def wire(sock, raw):
    return len(raw).to_bytes(4, 'big') + raw if host_ipc._stream(sock) else raw


def packet(sock, **updates):
    message = {'v': 1, 'seq': 1, 'op': 'reserve', 'ids': ['x']}
    message.update(updates)
    sock.sendall(wire(sock, json.dumps(message).encode()))


def test_gate_remote_store_and_real_runner_entrypoint(store, monkeypatch):
    proof = Proof()
    session, worker = make_session(store, proof)
    proxy = host_ipc.RemoteSlots(worker, A)
    gate = Gate(proxy, A, lambda _: Boundary())
    monkeypatch.setattr(opencode_runner.agent_runner, 'agent_url', lambda: None)

    def dispatch(cmd, **kwargs):
        assert store.counts() == (2, 1, 0)
        assert kwargs['require_cgroup'] is True
        assert 0 < kwargs['timeout'] <= 2
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(opencode_runner, 'run_in_process_group', dispatch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(session.serve)
        with bound(gate):
            assert opencode_runner._run_ai(['opencode'], timeout=2).returncode == 0
        proxy.close()
        assert result.result(timeout=3)
    assert proof.registered == proof.revoked and len(proof.revoked) == 1
    assert store.counts() == (2, 0, 0)


@pytest.mark.parametrize('updates', [
    {'v': 2}, {'v': True}, {'seq': 2}, {'seq': True}, {'op': 'claim'},
    {'op': 'finish_run'}, {'run_id': 'b'}, {'verified': True}, {'ids': ['../x']},
    {'ids': ['x', 'y']}, {'ids': [True]}, {'op': 'finish'}, {'op': 'cancel'},
])
def test_malformed_or_unauthorized_packet_refused(store, updates):
    proof = Proof()
    session, worker = make_session(store, proof)
    with worker, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        packet(worker, **updates)
        assert worker.recv(4096) == b''
        assert not future.result(timeout=3)
    assert store.counts() == (2, 0, 0)
    assert not proof.registered


@pytest.mark.parametrize('raw', [b'x' * 4097, b'{"v":1,"v":1}', b'[]', b'\xff'])
def test_invalid_raw_packet(store, raw):
    session, worker = make_session(store, Proof())
    with worker, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        worker.sendall(wire(worker, raw))
        assert worker.recv(4096) == b''
        assert not future.result(timeout=3)
    assert store.counts() == (2, 0, 0)


def test_forged_client_proof_does_not_release(store):
    proof = Proof(False)
    session, worker = make_session(store, proof)
    proxy = host_ipc.RemoteSlots(worker, A)
    attempt = Attempt(A.run_id, 'x')
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        assert proxy.request(attempt) == 'granted'
        with pytest.raises(SlotError):
            proxy.finish_attempt(attempt, lambda _: True)
        assert proxy.failed
        assert not future.result(timeout=3)
        with pytest.raises(SlotError):
            proxy.request(Attempt(A.run_id, 'another'))
    assert proof.revoked == [attempt]
    assert store.counts() == (2, 1, 0)


def test_lost_connection_never_refunds_granted_or_queued(store):
    prior = Attempt(B.run_id, 'prior')
    assert store.request(prior) == 'granted'
    assert store.request(Attempt(B.run_id, 'prior2')) == 'granted'
    session, worker = make_session(store, Proof())
    proxy = host_ipc.RemoteSlots(worker, A)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        assert proxy.request(Attempt(A.run_id, 'waiting')) == 'queued'
        proxy.close()
        assert not future.result(timeout=3)
    assert store.counts() == (2, 2, 1)


def test_lost_grant_retains_active(store):
    session, worker = make_session(store, Proof())
    packet(worker)
    worker.close()
    assert not session.serve()
    assert store.counts() == (2, 1, 0)


def test_pair_atomic_and_each_independent_proof(store):
    proof = Proof()
    session, worker = make_session(store, proof)
    proxy = host_ipc.RemoteSlots(worker, A)
    pair = (Attempt(A.run_id, 'x'), Attempt(A.run_id, 'y'))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        proxy.request_pair(pair)
        assert store.counts() == (2, 2, 0)
        for attempt in pair:
            proxy.finish_attempt(attempt, lambda _: True)
        proxy.close()
        assert future.result(timeout=3)
    assert proof.registered == proof.revoked == list(pair)


def test_pair_refused_without_partial_reservation(store):
    assert store.request(Attempt(B.run_id, 'prior')) == 'granted'
    session, worker = make_session(store, Proof())
    proxy = host_ipc.RemoteSlots(worker, A)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        with pytest.raises(SlotError):
            proxy.request_pair((Attempt(A.run_id, 'x'), Attempt(A.run_id, 'y')))
        assert not future.result(timeout=3)
    assert store.counts() == (2, 1, 0)


def test_cannot_finish_foreign_attempt_even_with_raw_packet(store):
    assert store.request(Attempt(B.run_id, 'foreign')) == 'granted'
    session, worker = make_session(store, Proof())
    with worker, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        packet(worker, op='finish', ids=['foreign'])
        assert worker.recv(4096) == b''
        assert not future.result(timeout=3)
    assert store.counts() == (2, 1, 0)


def test_sequence_replay_retains_slot(store):
    session, worker = make_session(store, Proof())
    with worker, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        packet(worker)
        assert host_ipc._recv(worker)['result'] == 'granted'
        packet(worker)
        assert worker.recv(4096) == b''
        assert not future.result(timeout=3)
    assert store.counts() == (2, 1, 0)


def test_client_rejects_wrong_response_sequence(store):
    host, worker = host_ipc.channel()
    proxy = host_ipc.RemoteSlots(worker, A)
    with host, ThreadPoolExecutor(max_workers=1) as pool:
        def fake():
            host_ipc._recv(host)
            host_ipc._send(host, {'v': 1, 'seq': 2, 'result': 'granted'})

        future = pool.submit(fake)
        with pytest.raises(SlotError):
            proxy.request(Attempt(A.run_id, 'x'))
        future.result(timeout=3)
    assert proxy.failed


def test_real_two_worker_processes_and_noninherited_fd(tmp_path):
    directory = tmp_path / 'registry'
    directory.mkdir(mode=0o700)
    store = Slots(directory, SlotPolicy('fixture', ('backend', 'flutter'), 2, 1))
    store.initialize()
    assert store.claim(A) == store.claim(B) == 'granted'
    # Only synthetic trusted supervisors receive the capability. A normal
    # subprocess does not inherit it; this is not UID/proc sandbox proof.
    code = '''
import os, socket, subprocess, sys, time
from opencode_pipeline.v2_host_ipc import RemoteSlots
from opencode_pipeline.parallel_slots import Attempt, Lease
fd = int(sys.argv[1]); run = sys.argv[2]; repo = sys.argv[3]; iid = int(sys.argv[4])
proxy = RemoteSlots(socket.socket(fileno=fd), Lease(run, repo, iid))
assert not os.get_inheritable(fd)
child = subprocess.run([sys.executable, '-c', 'import os,sys; assert not os.path.exists("/proc/self/fd/"+sys.argv[1])', str(fd)])
assert child.returncode == 0
for i in range(2):
    attempt = Attempt(run, run + str(i))
    deadline = time.monotonic() + 5
    while proxy.request(attempt) != 'granted':
        assert time.monotonic() < deadline
        time.sleep(.01)
    time.sleep(.05)
    proxy.finish_attempt(attempt, lambda _: True)
proxy.close()
'''
    sessions = [make_session(store, Proof(), lease, duration=10) for lease in (A, B)]
    children = []
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(session.serve) for session, _ in sessions]
            for (_, worker), lease in zip(sessions, (A, B), strict=True):
                fd = worker.fileno()
                assert not os.get_inheritable(fd)
                children.append(subprocess.Popen(
                    [sys.executable, '-c', code, str(fd), lease.run_id, lease.repo, str(lease.iid)],
                    pass_fds=(fd,), close_fds=True, cwd=Path(__file__).resolve().parents[1],
                ))
                worker.close()
            assert [child.wait(timeout=10) for child in children] == [0, 0]
            assert all(future.result(timeout=3) for future in futures)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
        for _, worker in sessions:
            worker.close()
    assert store.counts() == (2, 0, 0)
    assert all(len(session.proof.revoked) == 2 for session, _ in sessions)


@pytest.mark.parametrize('transport', ['auto', 'stream'])
@pytest.mark.parametrize('fault', [None, 'crash', 'proof', 'stop', 'partial'])
def test_ipc_controller_real_worker_lifecycle(tmp_path, fault, transport):
    from opencode_pipeline.multi_repo import Coordinator
    from opencode_pipeline.v2_host_controller import IpcController
    from tests.test_v2_l12_admission import pa_issue
    from tests.test_v2_l13_option_a import POLICY, layout, make_context
    from tests.test_v2_l13_option_a import A as lease

    directory = tmp_path / 'registry'
    directory.mkdir(mode=0o700)
    slots = Slots(directory, POLICY)
    slots.initialize()
    _, context = make_context(pa_issue(iid=lease.iid, repo=lease.repo))
    coordinator = Coordinator(slots, layout(tmp_path, slots), context)
    code = '''
import os, sys, time
from opencode_pipeline.v2_host_ipc import worker_gate
from opencode_pipeline.parallel_slots import Lease
class Boundary:
    def invoke(self, call, deadline): return call()
    def stop(self, deadline): return True
lease = Lease(sys.argv[2], sys.argv[3], int(sys.argv[4]))
with worker_gate(int(sys.argv[1]), lease, lambda _: Boundary(), deadline=time.monotonic()+5) as gate:
    def run(remaining):
        if sys.argv[5] == 'crash': os._exit(13)
        return 0
    assert gate.run(run, 3) == 0
'''

    class Handle(Proof):
        child = None

        def start(self, endpoint, deadline):
            fd = endpoint.fileno()
            self.child = subprocess.Popen(
                [sys.executable, '-c', code, str(fd), lease.run_id, lease.repo, str(lease.iid), str(fault)],
                pass_fds=(fd,), close_fds=True, cwd=Path(__file__).resolve().parents[1],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if fault == 'partial':
                raise OSError('partial start')

        def wait(self, deadline):
            return self.child.wait(timeout=max(.001, deadline-time.monotonic()))

        def stop(self, deadline):
            if self.child.poll() is None:
                self.child.kill()
            self.child.wait(timeout=max(.001, deadline-time.monotonic()))
            return fault != 'stop'

    handle = Handle(ok=fault != 'proof')

    class Backend:
        def prepare_ipc(self, worker, claimed):
            assert claimed == lease and worker.repo == lease.repo
            return handle

    controller = IpcController(coordinator, Backend(), transport=transport)
    if fault:
        with pytest.raises((SlotError, OSError)):
            controller.run(lease, time.monotonic()+8)
    else:
        assert controller.run(lease, time.monotonic()+8) == 0
    assert handle.child.poll() is not None
    assert slots.counts() == ((0, 0, 0) if fault is None else
                              (1, 1, 0) if fault in ('crash', 'proof') else (1, 0, 0))


def test_descriptor_passing_refused(store):
    session, worker = make_session(store, Proof())
    with worker, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        payload = b'{"v":1,"seq":1,"op":"reserve","ids":["x"]}'
        worker.sendmsg([wire(worker, payload)], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                    array.array('i', [worker.fileno()]))])
        assert worker.recv(4096) == b''
        assert not future.result(timeout=3)
    assert store.counts() == (2, 0, 0)


def test_queued_cancel_only(store):
    for name in ('prior', 'prior2'):
        assert store.request(Attempt(B.run_id, name)) == 'granted'
    session, worker = make_session(store, Proof())
    proxy = host_ipc.RemoteSlots(worker, A)
    attempt = Attempt(A.run_id, 'waiting')
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        assert proxy.request(attempt) == 'queued'
        proxy.cancel_queued(attempt)
        proxy.close()
        assert future.result(timeout=3)
    assert store.counts() == (2, 2, 0)


def test_register_failure_never_refunds(store):
    class BadProof(Proof):
        def register(self, attempt, deadline):
            raise OSError('private path must not escape')

    session, worker = make_session(store, BadProof())
    proxy = host_ipc.RemoteSlots(worker, A)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        with pytest.raises(SlotError, match='IPC interrompu'):
            proxy.request(Attempt(A.run_id, 'x'))
        assert not future.result(timeout=3)
    assert store.counts() == (2, 1, 0)


def test_deadline_refuses_new_reservation(store):
    session, worker = make_session(store, Proof(), duration=.03)
    proxy = host_ipc.RemoteSlots(worker, A)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        time.sleep(.05)
        with pytest.raises(SlotError):
            proxy.request(Attempt(A.run_id, 'x'))
        assert not future.result(timeout=3)
    assert store.counts() == (2, 0, 0)


@pytest.mark.parametrize('transport', ['seqpacket', 'stream'])
def test_explicit_transport_roundtrip(store, transport):
    try:
        host, worker = host_ipc.channel(transport)
    except OSError:
        if transport == 'seqpacket' and sys.platform == 'darwin':
            pytest.skip('SEQPACKET unavailable on this host; stream tested separately')
        raise
    session = host_ipc.HostSession(host, store, A, Proof(), time.monotonic() + 5)
    proxy = host_ipc.RemoteSlots(worker, A)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(session.serve)
        attempt = Attempt(A.run_id, 'portable')
        assert proxy.request(attempt) == 'granted'
        proxy.finish_attempt(attempt, lambda _: True)
        proxy.close()
        assert result.result(timeout=3)
    assert store.counts() == (2, 0, 0)


@pytest.mark.parametrize('raw', [b'\x00\x00\x10\x01', b'\x00\x00\x00\x04{}',
                                 b'\x00\x00', b'\x00\x00\x00\x00'])
def test_stream_rejects_incomplete_or_oversize(store, raw):
    host, worker = host_ipc.channel('stream')
    session = host_ipc.HostSession(host, store, A, Proof(), time.monotonic() + 5)
    with worker, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(session.serve)
        worker.sendall(raw)
        worker.shutdown(socket.SHUT_WR)
        assert worker.recv(4096) == b''
        assert not future.result(timeout=3)
    assert store.counts() == (2, 0, 0)


def test_stream_fragmented_and_coalesced_frames():
    host, worker = host_ipc.channel('stream')
    with host, worker:
        payload = wire(worker, b'{"a":1}') + wire(worker, b'{"b":2}')
        for byte in payload[:5]:
            worker.sendall(bytes([byte]))
        worker.sendall(payload[5:])
        assert host_ipc._recv(host) == {'a': 1}
        assert host_ipc._recv(host) == {'b': 2}


def test_stream_rejects_descriptors():
    host, worker = host_ipc.channel('stream')
    with host, worker:
        worker.sendmsg([wire(worker, b'{"a":1}')], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                                      array.array('i', [worker.fileno()]))])
        with pytest.raises(SlotError):
            host_ipc._recv(host)


def test_explicit_invalid_transport():
    with pytest.raises(SlotError):
        host_ipc.channel('invalid')
