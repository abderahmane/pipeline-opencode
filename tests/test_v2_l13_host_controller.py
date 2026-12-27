from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from benchmarks.parity import cgroup_fixture, host_worker
from opencode_pipeline import opencode_runner, origin_runtime
from opencode_pipeline.ecc_parallel_supervisor import run_candidate_pair
from opencode_pipeline.host_slots import Gate, bound, current
from opencode_pipeline.model_fallback import FallbackPolicy
from opencode_pipeline.multi_repo import Coordinator
from opencode_pipeline.parallel_slots import Attempt, SlotError, SlotPolicy, Slots
from opencode_pipeline.v2_host_controller import HostController
from tests.test_ecc_parallel_supervisor import Backend as AuditBackend
from tests.test_ecc_parallel_supervisor import setup_pair as setup_pair
from tests.test_origin_budget import ROOT, Reader
from tests.test_origin_runtime import observation as observation
from tests.test_v2_l12_admission import pa_issue
from tests.test_v2_l13_option_a import POLICY, A, B, layout, make_context


@pytest.fixture
def slots(tmp_path):
    directory = tmp_path / 'global-registry'
    directory.mkdir(mode=0o700)
    store = Slots(directory, POLICY)
    store.initialize()
    return store


def states(slots):
    with sqlite3.connect(slots.path) as conn:
        return conn.execute('SELECT run,state FROM attempts ORDER BY ticket').fetchall()


class Boundary:
    """Host fixture; its True value is not a cgroup attestation."""

    def __init__(self, slots, fault=None):
        self.slots = slots
        self.fault = fault
        self.stopped = False

    def invoke(self, call, deadline):
        assert self.slots.counts()[1] == 1
        assert deadline > time.monotonic()
        result = call()
        if self.fault == 'double':
            call()
        if self.fault == 'partial':
            raise OSError('partial launch')
        return result

    def stop(self, deadline):
        self.stopped = True
        assert self.slots.counts()[1] == 1
        if self.fault == 'stop-error':
            raise OSError('cleanup')
        return self.fault != 'uncertain'


def gate(slots, fault=None):
    assert slots.claim(A) == 'granted'
    return Gate(slots, A, lambda _: Boundary(slots, fault))


def test_actual_runner_retries_and_fallback_each_have_grant(slots, tmp_path, monkeypatch, observation):
    config, origin = observation
    origin_runtime.configure(config, Reader(), [{'row_number': 3}], resume=False)
    g = gate(slots)
    seen = []
    monkeypatch.setattr(opencode_runner.agent_runner, 'agent_url', lambda: None)

    def transport(cmd, **kwargs):
        assert slots.counts() == (1, 1, 0)
        assert origin.usage(ROOT).pending == 1
        assert kwargs['require_cgroup'] is True
        assert 0 < kwargs['timeout'] <= 10
        seen.append(cmd[cmd.index('--model') + 1])
        kwargs['stdout'].write('status 503' if len(seen) <= 2 else 'OK')
        return subprocess.CompletedProcess(cmd, int(len(seen) <= 2))

    monkeypatch.setattr(opencode_runner, 'run_in_process_group', transport)
    repo = tmp_path / 'repo'
    repo.mkdir()
    policy = FallbackPolicy(models=('secondary',), max_attempts_per_model=2,
                            max_retries_transient=1, backoff_base_sec=.01)
    with bound(g):
        code, _ = opencode_runner.run_task(repo, 'prompt', 'primary', 10, tmp_path / 'run.log', fallback=policy)
    assert code == 0 and seen == ['primary', 'primary', 'secondary']
    assert states(slots) == [(A.run_id, 'done')] * 3
    assert origin.usage(ROOT).calls == 3 and origin.usage(ROOT).pending == 0
    assert current() is None


@pytest.mark.parametrize('remote', [False, True])
def test_slug_and_probe_are_covered(slots, tmp_path, monkeypatch, remote):
    g = gate(slots)
    monkeypatch.setattr(opencode_runner.agent_runner, 'agent_url', lambda: 'fixture' if remote else None)
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    seen = []

    def transport(cmd, **kwargs):
        assert slots.counts()[1] == 1
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, 'slug_fixture\n', '')

    if remote:
        monkeypatch.setattr(opencode_runner.agent_runner, 'run_remote', transport)
    else:
        monkeypatch.setattr(opencode_runner, 'run_in_process_group', transport)
    with bound(g):
        assert opencode_runner.generate_branch_name(tmp_path, 'fixture', 'model').startswith('feat_slug_fixture_')
        assert opencode_runner.probe_model('model', 3)[0]
    assert len(seen) == 2 and states(slots) == [(A.run_id, 'done')] * 2


def test_default_route_does_not_consult_registry(monkeypatch):
    monkeypatch.setattr(opencode_runner.agent_runner, 'agent_url', lambda: None)
    expected = subprocess.CompletedProcess(['opencode'], 0)
    monkeypatch.setattr(opencode_runner, 'run_in_process_group', lambda *_a, **_k: expected)
    assert opencode_runner._run_ai(['opencode'], timeout=1) is expected


@pytest.mark.parametrize('fault', ['uncertain', 'stop-error'])
def test_unknown_termination_preserves_slot_and_blocks_retry(slots, fault):
    g = gate(slots, fault)
    with pytest.raises((SlotError, OSError)):
        g.run(lambda _: 0, 1)
    assert slots.counts() == (1, 1, 0) and g.poisoned
    with pytest.raises(SlotError):
        g.run(lambda _: pytest.fail('must not launch'), 1)
    assert states(slots) == [(A.run_id, 'active')]


def test_partial_launch_can_only_release_after_cleanup(slots):
    g = gate(slots, 'partial')
    with pytest.raises(OSError):
        g.run(lambda _: 0, 1)
    assert states(slots) == [(A.run_id, 'done')]


def test_adapter_cannot_dispatch_twice_on_one_grant(slots):
    g = gate(slots, 'double')
    calls = []
    with pytest.raises(SlotError):
        g.run(lambda _: calls.append(1), 1)
    assert calls == [1] and g.poisoned


def test_no_launch_when_fifo_deadline_expires(slots):
    g = gate(slots)
    assert slots.claim(B) == 'granted'
    prior = Attempt(B.run_id, 'prior')
    assert slots.request(prior) == 'granted'
    with pytest.raises(SlotError, match='échéance'):
        g.run(lambda _: pytest.fail('no grant'), .08)
    assert states(slots) == [(B.run_id, 'active'), (A.run_id, 'cancelled')]


def test_queued_gate_gets_only_remaining_timeout(slots):
    g = gate(slots)
    assert slots.claim(B) == 'granted'
    prior = Attempt(B.run_id, 'prior')
    assert slots.request(prior) == 'granted'
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(g.run, lambda remaining: remaining, 2.0)
        deadline = time.monotonic() + 1
        while slots.counts()[2] == 0 and time.monotonic() < deadline:
            time.sleep(.01)
        assert slots.counts() == (2, 1, 1)
        time.sleep(.1)
        slots.finish_attempt(prior, lambda _: True)
        assert 0 < result.result(timeout=3) < 1.95
    assert slots.counts() == (2, 0, 0)


def test_run_deadline_cannot_be_extended_by_attempt(slots):
    g = gate(slots)
    g.run_deadline = time.monotonic() + .5
    assert 0 < g.run(lambda remaining: remaining, 100) <= .5
    g.run_deadline = time.monotonic() - 1
    with pytest.raises(SlotError):
        g.run(lambda _: pytest.fail('expired'), 10)


def test_run_task_first_attempt_respects_task_deadline(slots, tmp_path, monkeypatch):
    g = gate(slots)
    monkeypatch.setattr(opencode_runner.agent_runner, 'agent_url', lambda: None)
    monkeypatch.setattr(opencode_runner, 'run_in_process_group', lambda *_a, **_k: pytest.fail('expired'))
    with bound(g), pytest.raises(SlotError):
        opencode_runner.run_task(tmp_path, 'p', 'm', 5, tmp_path / 'log', deadline_monotonic=time.monotonic()-1)
    assert states(slots) == []


def test_pair_atomic_failure_does_not_insert_one_token(slots):
    g = gate(slots)
    with pytest.raises(SlotError, match='capacité'):
        g.reserve_pair()
    assert states(slots) == []


def two_slots(tmp_path):
    directory = tmp_path / 'pair-registry'
    directory.mkdir(mode=0o700)
    store = Slots(directory, SlotPolicy('central', POLICY.repos, 2, 2))
    store.initialize()
    assert store.claim(A) == 'granted'
    return store


def test_pair_is_atomic_on_duplicate(tmp_path):
    store = two_slots(tmp_path)
    old = Attempt(A.run_id, 'old')
    store.request(old)
    store.finish_attempt(old, lambda _: True)
    with pytest.raises(SlotError, match='déjà'):
        store.request_pair((Attempt(A.run_id, 'new'), old))
    assert states(store) == [(A.run_id, 'done')]


def test_pair_does_not_jump_fifo(tmp_path):
    store = two_slots(tmp_path)
    assert store.claim(B) == 'granted'
    prior = [Attempt(B.run_id, f'prior-{i}') for i in range(3)]
    assert [store.request(item) for item in prior] == ['granted', 'granted', 'queued']
    for item in prior[:2]:
        store.finish_attempt(item, lambda _: True)
    with pytest.raises(SlotError, match='FIFO'):
        store.request_pair((Attempt(A.run_id, 'a1'), Attempt(A.run_id, 'a2')))
    assert store.counts() == (2, 0, 1)


def test_ecc_pair_refuses_without_two_tokens(setup_pair, slots):
    config, origin, repo, budget = setup_pair
    g = gate(slots)
    backend = AuditBackend(origin)
    with bound(g):
        result = run_candidate_pair(repo, config, backend, task_budget=budget)
    assert result.blocked and all(event[0] != 'start' for event in backend.events)
    assert states(slots) == []


@pytest.mark.parametrize('fault,expected', [(None, ['done','done']), ('cleanup-error', ['active','done']), ('fail', ['done','done'])])
def test_ecc_two_global_tokens_released_by_host_stop(setup_pair, tmp_path, fault, expected, monkeypatch):
    config, origin, repo, budget = setup_pair
    store = two_slots(tmp_path)
    g = Gate(store, A, lambda _: pytest.fail('pair must not reserve inside workers'))
    backend = AuditBackend(origin, fault)
    original = backend.prepare

    def prepare(request):
        handle = original(request)
        start = handle.start

        def checked():
            assert store.counts()[1] == 2
            start()
        monkeypatch.setattr(handle, 'start', checked)
        return handle

    monkeypatch.setattr(backend, 'prepare', prepare)
    with bound(g):
        result = run_candidate_pair(repo, config, backend, task_budget=budget)
    assert [state for _, state in states(store)] == expected
    assert bool(result.blocked) == (fault is not None)


class WorkerHandle:
    def __init__(self, store, fault=None):
        self.store = store
        self.fault = fault
        self.started = False

    def prepare_attempt(self, attempt):
        return Boundary(self.store)

    def run(self, deadline):
        self.started = True
        assert current() is not None and self.store.counts()[0] == 1
        if self.fault == 'launch':
            raise OSError('partial')
        return current().run(lambda _: 0, 1)

    def stop(self, deadline):
        return self.fault != 'stop'


class WorkerBackend:
    def __init__(self, store, fault=None):
        self.handle = WorkerHandle(store, fault)

    def prepare(self, worker, lease):
        assert worker.repo == lease.repo
        return self.handle


@pytest.mark.parametrize('fault', [None,'launch','stop'])
def test_controller_claims_and_preserves_uncertain_worker(slots, tmp_path, fault):
    _, context = make_context(pa_issue(iid=A.iid, repo=A.repo))
    backend = WorkerBackend(slots, fault)
    controller = HostController(Coordinator(slots, layout(tmp_path, slots), context), backend)
    if fault:
        with pytest.raises((SlotError, OSError)):
            controller.run(A, time.monotonic()+5)
    else:
        assert controller.run(A, time.monotonic()+5) == 0
    assert backend.handle.started
    assert slots.counts() == ((1,0,0) if fault else (0,0,0))
    assert current() is None


def test_controller_never_starts_refused_issue(slots, tmp_path):
    issue = pa_issue(iid=A.iid, repo=A.repo)
    issue['labels'].remove('pa::released')
    _, context = make_context(issue)
    backend = WorkerBackend(slots)
    controller = HostController(Coordinator(slots, layout(tmp_path, slots), context), backend)
    with pytest.raises(SlotError):
        controller.run(A, time.monotonic()+5)
    assert not backend.handle.started and slots.counts() == (0,0,0)


def test_real_process_at_attempt_boundary_is_reaped(slots):
    # Actual subprocess, not real OpenCode or cgroup qualification.
    child = []

    class ProcessBoundary(Boundary):
        def stop(self, deadline):
            return bool(child) and child[0].poll() is not None

    g = Gate(slots, A, lambda _: ProcessBoundary(slots))
    slots.claim(A)

    def execute(timeout):
        proc = subprocess.Popen([sys.executable, '-I', '-c', 'pass'])
        child.append(proc)
        return proc.wait(timeout=timeout)

    assert g.run(execute, 5) == 0
    assert slots.counts() == (1,0,0)


def test_fixture_preflight_refuses_readonly_actual_kernel(tmp_path):
    mountinfo = Path('/proc/self/mountinfo')
    if not mountinfo.exists():
        pytest.skip('Linux required')
    try:
        cgroup_fixture.mount_root(mountinfo.read_text(), cgroup_fixture.ROOT)
    except ValueError:
        delegates = (cgroup_fixture.ROOT / ('opencode-bench-' + 'a'*32),
                     cgroup_fixture.ROOT / ('opencode-bench-' + 'b'*32))
        with pytest.raises(ValueError):
            host_worker._run_fixture(tmp_path / 'never', delegates, 30)
        assert not (tmp_path / 'never').exists()
    else:
        pytest.skip('positive host recipe requires two dedicated delegates')


def test_two_controllers_share_one_token_with_real_fixture_processes(slots, tmp_path):
    import threading

    reader, context = make_context(pa_issue(iid=A.iid, repo=A.repo))
    reader.issues[B.iid] = pa_issue(iid=B.iid, repo=B.repo)
    reader.events[B.iid] = reader.events[A.iid]
    rendezvous = threading.Barrier(2, timeout=5)
    children = []

    class ProcessBoundary(Boundary):
        def __init__(self):
            super().__init__(slots)
            self.child = None

        def invoke(self, call, deadline):
            assert slots.counts()[1] == 1
            self.child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(.03)'])
            children.append(self.child)
            return call()

        def stop(self, deadline):
            if self.child is None:
                return True
            if self.child.poll() is None:
                self.child.kill()
            self.child.wait(timeout=max(.01, deadline-time.monotonic()))
            return self.child.poll() is not None

    class Handle:
        def prepare_attempt(self, attempt):
            return ProcessBoundary()

        def run(self, deadline):
            rendezvous.wait()
            assert current() is not None
            for _ in range(2):
                current().run(lambda _: time.sleep(.06), 4)
            return 0

        def stop(self, deadline):
            return True  # trusted fixture; no actual sandbox attestation

    class Backend:
        def prepare(self, worker, lease):
            return Handle()

    controller = HostController(Coordinator(slots, layout(tmp_path, slots), context), Backend())
    deadline = time.monotonic()+10
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(controller.run, lease, deadline) for lease in (A, B)]
        assert [future.result(timeout=12) for future in futures] == [0, 0]
    assert len(children) == 4 and all(child.poll() is not None for child in children)
    assert states(slots).count((A.run_id, 'done')) == states(slots).count((B.run_id, 'done')) == 2
    assert slots.counts() == (0, 0, 0)


def test_uncertain_cleanup_cannot_be_swallowed_as_runner_oserror(slots, tmp_path, monkeypatch):
    g = gate(slots, 'stop-error')
    calls = []
    monkeypatch.setattr(opencode_runner.agent_runner, 'agent_url', lambda: None)

    def transport(cmd, **kwargs):
        calls.append(cmd)
        kwargs['stdout'].write('OK')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(opencode_runner, 'run_in_process_group', transport)
    with bound(g), pytest.raises(SlotError, match='nettoyage'):
        opencode_runner.run_task(tmp_path, 'p', 'm', 2, tmp_path / 'log', max_tries=2)
    assert len(calls) == 1 and slots.counts() == (1, 1, 0)


@pytest.mark.parametrize('cleanup_ok', [True, False])
def test_docker_recipe_reserves_both_and_retains_unconfirmed_token(tmp_path, monkeypatch, cleanup_ok):
    import os

    from benchmarks.parity import ecc_docker
    from opencode_pipeline.ecc import _Snapshot
    from opencode_pipeline.ecc_parallel import AuditEvidence
    from opencode_pipeline.ecc_parallel_supervisor import AuditReceipt

    if os.geteuid() != 0:
        pytest.skip('operator-only recipe wrapper; registry tests are unprivileged')
    root = tmp_path / 'recipe'
    observed = []
    original_open = os.open

    def private_test_lock(path, *args, **kwargs):
        if path == '/run/lock/opencode-ecc-recipe.lock':
            return original_open(tmp_path / 'fixture.lock', *args, **kwargs)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(ecc_docker.os, 'open', private_test_lock)

    class Handle:
        mount_verified = witness_verified = True
        host_proof = witness_proof = cleanup_proof = {}

        def __init__(self, request):
            self.request = request

        def start(self):
            store = Slots(root / 'global-slots', SlotPolicy('fixture-only', ('ecc-fixture',), 1, 2))
            assert store.counts() == (1, 2, 0)
            observed.append(self.request.phase)

        def collect(self, deadline):
            request = self.request
            evidence = AuditEvidence(request.phase, request.snapshot, 0, 'VERDICT: PASS', True, True, False)
            return AuditReceipt(request.job_id, request.model, 1, .01, evidence)

        def stop(self, deadline):
            return cleanup_ok or self.request.phase == 'review'

    class Backend:
        def __init__(self, root, image, delegates):
            self.snapshot = _Snapshot('a', 'b', 'main')
            self.handles = {}

        def prepare(self, request):
            self.handles[request.phase] = Handle(request)

    monkeypatch.setattr(ecc_docker, 'Backend', Backend)
    report = ecc_docker.run_recipe(root, 'sha256:' + 'a'*64, (tmp_path / 'a', tmp_path / 'b'), 5)
    assert observed == ['security', 'review']
    assert report['smoke_passed'] is cleanup_ok
    assert report['campaign_admissible'] is False
    # On a failure, the run cannot be released; inspect durable state directly.
    store = Slots(root / 'global-slots', SlotPolicy('fixture-only', ('ecc-fixture',), 1, 2))
    assert store.counts() == ((0,0,0) if cleanup_ok else (1,1,0))


def test_host_poisoned_gate_retains_run_even_after_stop(slots, tmp_path):
    _, context = make_context(pa_issue(iid=A.iid, repo=A.repo))
    backend = WorkerBackend(slots)

    def poisoned(deadline):
        gate = current()
        gate.poisoned = True
        return 0

    backend.handle.run = poisoned
    controller = HostController(Coordinator(slots, layout(tmp_path, slots), context), backend)
    with pytest.raises(SlotError):
        controller.run(A, time.monotonic()+5)
    assert slots.counts() == (1, 0, 0)
