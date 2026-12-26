from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from benchmarks.parity import dual_v1, dual_v1_agent, dual_v1_wire, smoke_recipe
from opencode_pipeline import opencode_runner
from opencode_pipeline import v3_host_ipc as host_ipc
from opencode_pipeline.host_slots import Gate, bound
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)

REPO = dual_v1_wire.REPOS[0]
LEASE = Lease('run', REPO, 1)
IMAGE = 'sha256:' + 'a' * 64


def test_private_fd_transfer_real_socket():
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    host, worker = host_ipc.channel()
    with sender, receiver, host, worker:
        dual_v1_wire.send_fd(sender, worker)
        with dual_v1_wire.recv_fd(receiver) as received:
            assert not os.get_inheritable(received.fileno())
            assert dual_v1_wire.peer(sender)[0] == os.getpid()
            worker.close()
            received.send(b'hello')
            assert host.recv(16) == b'hello'


def test_fd_bootstrap_in_separate_process():
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    host, worker = host_ipc.channel()
    with sender, receiver, host, worker:
        script = ('import socket,sys; from benchmarks.parity.dual_v1_wire import recv_fd; '
                  's=socket.socket(fileno=int(sys.argv[1])); w=recv_fd(s); w.send(b"child")')
        proc = subprocess.Popen([sys.executable, '-c', script, str(receiver.fileno())], pass_fds=(receiver.fileno(),))
        receiver.close()
        dual_v1_wire.send_fd(sender, worker)
        host.settimeout(5)
        assert host.recv(32) == b'child'
        assert proc.wait(timeout=5) == 0


def test_bootstrap_no_fd_refused():
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with sender, receiver:
        sender.send(b'V1')
        with pytest.raises(SlotError):
            dual_v1_wire.recv_fd(receiver)


def request(**kw):
    return {'cmd': ['opencode', 'run', '--model', 'bench-fixture/dev', '--variant', 'high', '--', 'test'],
            'cwd': f'/data/{REPO}', 'timeout': 20, 'config': {'permission': {'bash': {'git push*': 'deny'}}},
            'merge': True, **kw}


@pytest.mark.parametrize('changes', [
    {'cwd': '/state'}, {'cmd': ['sh', '-c', 'bad']}, {'timeout': True}, {'timeout': float('inf')},
    {'config': {'plugin': ['x']}}, {'cmd': ['opencode', 'run', '--model', 'real/model', '--', 'x']},
    {'cmd': ['opencode', 'run', '--model', 'bench-fixture/dev', '--dir', '/state', '--', 'x']},
    {'merge': 1},
])
def test_invalid_execution_scope(changes):
    with pytest.raises(SlotError):
        dual_v1_wire.validate_request(request(**changes), REPO)


def test_valid_request_retains_permissions():
    assert dual_v1_wire.validate_request(request(), REPO)['config']['permission']['bash']['git push*'] == 'deny'


def test_mailbox_rejects_links_replay_and_fifo(tmp_path):
    path = tmp_path / 'msg'
    dual_v1_wire.write_json(path, request())
    assert dual_v1_wire.read_json(path) == request()
    with pytest.raises(FileExistsError):
        dual_v1_wire.write_json(path, {})
    link = tmp_path / 'link'
    link.symlink_to(path)
    with pytest.raises(OSError):
        dual_v1_wire.read_json(link)
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo)
    with pytest.raises(SlotError):
        dual_v1_wire.read_json(fifo)


class Proof:
    def __init__(self, mailbox, slots):
        self.mailbox = mailbox
        self.slots = slots
        self.events = []

    def register(self, attempt, deadline):
        self.events.append(('register', attempt))

    def execute(self, attempt, deadline):
        assert self.slots.counts() == (1, 1, 0)
        self.events.append(('execute', attempt))
        data = dual_v1_wire.read_json(self.mailbox / dual_v1_wire.file_name(attempt, 'request'))
        assert data['cmd'][3] == 'bench-fixture/dev'
        dual_v1_wire.write_json(self.mailbox / dual_v1_wire.file_name(attempt, 'reply'), {'code': 0, 'out': 'ok', 'err': ''})

    def revoke_and_verify(self, attempt, deadline):
        self.events.append(('revoke', attempt))
        return True


@pytest.fixture
def session(tmp_path):
    ledger = tmp_path / 'registry'
    ledger.mkdir(mode=0o700)
    slots = Slots(ledger, SlotPolicy('fixture', (REPO,), 1, 1))
    slots.initialize()
    assert slots.claim(LEASE) == 'granted'
    mailbox = tmp_path / 'private'
    mailbox.mkdir()
    proof = Proof(mailbox, slots)
    host, worker = host_ipc.channel()
    with host, worker:
        server = dual_v1_wire.RecipeSession(host, slots, LEASE, proof, time.monotonic() + 5, executor=proof)
        yield server, worker, proof, slots, mailbox


def test_real_runner_dispatch_through_ipc(session, monkeypatch):
    server, worker, proof, slots, mailbox = session
    remote = dual_v1_wire.RecipeRemote(worker, LEASE)
    dispatch = dual_v1_wire.Dispatch(remote, mailbox, REPO)
    gate = Gate(remote, LEASE, dispatch.prepare, dispatcher=dispatch)

    def forbidden(*args, **kwargs):
        raise AssertionError('uncontained dispatch used')

    monkeypatch.setattr(opencode_runner, 'run_in_process_group', forbidden)
    monkeypatch.setattr(opencode_runner.agent_runner, 'run_remote', forbidden)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(server.serve)
        with bound(gate):
            result = opencode_runner._run_ai(request()['cmd'], cwd=Path(f'/data/{REPO}'), timeout=2,
                                             env={'OPENCODE_CONFIG_CONTENT': json.dumps(request()['config'])},
                                             capture_output=True, text=True)
            assert result.stdout == 'ok'
        remote.close()
        assert task.result(timeout=5)
    assert [event for event, _ in proof.events] == ['register', 'execute', 'revoke']
    assert slots.counts() == (1, 0, 0)


def test_execute_without_authorization(session):
    server, worker, proof, slots, _ = session
    remote = dual_v1_wire.RecipeRemote(worker, LEASE)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(server.serve)
        with pytest.raises(SlotError):
            remote.execute(Attempt('run', 'a' * 32), 1)
        assert not task.result(timeout=3)
    assert proof.events == []
    assert slots.counts() == (1, 0, 0)


def test_agent_command_does_not_mount_ipc_state_or_cgroup(tmp_path):
    repo = tmp_path / REPO
    inputs = tmp_path / 'input'
    repo.mkdir()
    inputs.mkdir()
    group = dual_v1.ROOT / ('opencode-bench-' + 'a' * 32) / ('attempt-' + 'b' * 32)
    cmd = dual_v1.agent_command(IMAGE, 'bench-' + 'c' * 32, group, repo, inputs, REPO)
    mounts = [cmd[i + 1] for i, item in enumerate(cmd) if item == '--mount']
    assert len(mounts) == 2
    assert f'dst=/data/{REPO}' in mounts[0]
    assert 'dst=/agent-input' in mounts[1] and mounts[1].endswith(',readonly')
    assert '--network=none' in cmd and '--cgroupns=private' in cmd
    assert '--cap-drop=ALL' in cmd and '--read-only' in cmd
    assert not any('/dual-private' in item or '/state' in item or 'docker.sock' in item for item in cmd)


def test_unconfirmed_create_never_releases():
    class Docker:
        def invoke(self, args, deadline):
            assert args[0] == 'container'
            return ''
    assert not dual_v1.verified_remove(Docker(), 'name', None, time.monotonic() + 1)


def test_real_child_output_and_local_provider_config(monkeypatch, tmp_path):
    monkeypatch.setenv('PATH', os.defpath)
    data = request(cmd=[sys.executable, '-c', 'import os,json; print(json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])["permission"]["bash"]["git push*"])'], cwd=str(tmp_path))
    result = dual_v1_agent.run_agent(data, REPO)
    assert result['code'] == 0 and result['out'].strip() == 'deny'
    assert result['events'] == []


def test_two_real_synthetic_git_repositories(tmp_path):
    a, b = (smoke_recipe.prepare(tmp_path / str(i), IMAGE, repo=repo) for i, repo in enumerate(dual_v1_wire.REPOS))
    assert a['launch']['argv'] != b['launch']['argv']
    for i, repo in enumerate(dual_v1_wire.REPOS):
        assert f'repos: {repo}' in (tmp_path / str(i) / 'corpus/smoke.md').read_text()
        assert (tmp_path / str(i) / 'source/result.txt').read_text() == 'old\n'


def test_execution_replay_keeps_token(session):
    server, worker, proof, slots, mailbox = session
    remote = dual_v1_wire.RecipeRemote(worker, LEASE)
    attempt = Attempt('run', 'a' * 32)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(server.serve)
        assert remote.request(attempt) == 'granted'
        dual_v1_wire.write_json(mailbox / dual_v1_wire.file_name(attempt, 'request'), request())
        remote.execute(attempt, 1)
        with pytest.raises(SlotError):
            remote.execute(attempt, 1)
        assert not task.result(timeout=3)
    assert [event for event, _ in proof.events] == ['register', 'execute']
    assert slots.counts() == (1, 1, 0)


def test_dispatch_refuses_cgroup_opt_out(session, monkeypatch):
    _, worker, _, _, mailbox = session
    remote = dual_v1_wire.RecipeRemote(worker, LEASE)
    dispatch = dual_v1_wire.Dispatch(remote, mailbox, REPO)
    monkeypatch.setenv('PIPELINE_CGROUP_REQUIRED', 'false')
    with pytest.raises(SlotError, match='mandatory cgroup'):
        dispatch(request()['cmd'], timeout=1)


def container_info(tmp_path):
    mounts = {f'/data/{REPO}': (tmp_path / REPO, True), '/agent-input': (tmp_path / 'input', False)}
    data = {'Image': IMAGE, 'Config': {'User': '1000:1000', 'Env': []},
            'State': {'Running': True, 'Pid': 123},
            'HostConfig': {'Privileged': False, 'NetworkMode': 'none', 'PidMode': 'private', 'IpcMode': 'private',
                           'CgroupnsMode': 'private', 'CgroupParent': '/fixture/attempt', 'ReadonlyRootfs': True,
                           'CapDrop': ['ALL'], 'SecurityOpt': ['no-new-privileges'], 'RestartPolicy': {'Name': 'no'}},
            'Mounts': [{'Type': 'bind', 'Destination': dst, 'Source': str(src), 'RW': rw}
                       for dst, (src, rw) in mounts.items()]}
    return data, mounts


@pytest.mark.parametrize('mutation', ['ipc', 'cgroup', 'network', 'privileged', 'credential', 'pid', 'extra-mount', 'writable-input'])
def test_host_inspect_refuses_bad_configuration(tmp_path, mutation):
    info, mounts = container_info(tmp_path)
    assert dual_v1.verify_container(info, IMAGE, '/fixture/attempt', agent=True, mounts=mounts) == 123
    host = info['HostConfig']
    if mutation == 'ipc':
        host['IpcMode'] = 'host'
    elif mutation == 'cgroup':
        host['CgroupnsMode'] = 'host'
    elif mutation == 'network':
        host['NetworkMode'] = 'bridge'
    elif mutation == 'privileged':
        host['Privileged'] = True
    elif mutation == 'credential':
        info['Config']['Env'] = ['OPENAI_API_KEY=fixture-canary']
    elif mutation == 'pid':
        host['PidMode'] = 'host'
    elif mutation == 'extra-mount':
        info['Mounts'].append({'Type': 'bind', 'Destination': '/dual-private', 'Source': '/private', 'RW': True})
    else:
        info['Mounts'][1]['RW'] = True
    with pytest.raises(SlotError):
        dual_v1.verify_container(info, IMAGE, '/fixture/attempt', agent=True, mounts=mounts)


def test_two_real_supervisors_share_one_attempt_slot(tmp_path):
    ledger = tmp_path / 'ledger'
    ledger.mkdir(mode=0o700)
    repos = dual_v1_wire.REPOS
    slots = Slots(ledger, SlotPolicy('fixture', repos, 2, 1))
    slots.initialize()
    leases = [Lease(f'run-{i}', repo, i) for i, repo in enumerate(repos, 1)]
    for lease in leases:
        assert slots.claim(lease) == 'granted'
    events = []

    class Witness:
        def __init__(self, mailbox):
            self.mailbox = mailbox

        def register(self, attempt, deadline):
            assert slots.counts()[1] == 1
            events.append(('reserve', attempt.run_id))

        def execute(self, attempt, deadline):
            assert slots.counts()[1] == 1
            time.sleep(.1)
            data = dual_v1_wire.read_json(self.mailbox / dual_v1_wire.file_name(attempt, 'request'))
            assert data['cmd'][3] == 'bench-fixture/dev'
            dual_v1_wire.write_json(self.mailbox / dual_v1_wire.file_name(attempt, 'reply'), {'code': 0, 'out': 'ok', 'err': ''})

        def revoke_and_verify(self, attempt, deadline):
            assert slots.counts()[1] == 1
            events.append(('revoke', attempt.run_id))
            return True

    script = '''import os,socket,sys
from pathlib import Path
from benchmarks.parity.dual_v1_wire import Dispatch, RecipeRemote
from opencode_pipeline.host_slots import Gate,bound
from opencode_pipeline.parallel_slots import Lease
from opencode_pipeline.opencode_runner import _run_ai
fd,run,repo,iid,mailbox = sys.argv[1:]
with socket.socket(fileno=int(fd)) as endpoint:
    remote=RecipeRemote(endpoint,Lease(run,repo,int(iid)))
    dispatch=Dispatch(remote,Path(mailbox),repo)
    gate=Gate(remote,remote.lease,dispatch.prepare,dispatcher=dispatch)
    with bound(gate):
        result=_run_ai(['opencode','run','--model','bench-fixture/dev','--','fixture'],cwd=Path('/data')/repo,timeout=4,env={},capture_output=True,text=True)
        assert result.returncode == 0 and result.stdout == 'ok'
'''
    processes = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        sessions = []
        try:
            for i, lease in enumerate(leases):
                mailbox = tmp_path / f'mail-{i}'
                mailbox.mkdir()
                host, child = host_ipc.channel()
                witness = Witness(mailbox)
                server = dual_v1_wire.RecipeSession(host, slots, lease, witness, time.monotonic() + 10, executor=witness)
                sessions.append(pool.submit(server.serve))
                with child:
                    processes.append(subprocess.Popen([sys.executable, '-c', script, str(child.fileno()),
                                                       lease.run_id, lease.repo, str(lease.iid), str(mailbox)], pass_fds=(child.fileno(),)))
            for proc in processes:
                assert proc.wait(timeout=10) == 0
            assert all(future.result(timeout=10) for future in sessions)
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
    assert [e[0] for e in events] == ['reserve', 'revoke', 'reserve', 'revoke']
    assert events[0][1] != events[2][1]
    assert slots.counts() == (2, 0, 0)


def test_verified_remove_known_identity_requires_absence():
    identifier = 'a' * 64

    class Docker:
        def __init__(self):
            self.present = True

        def invoke(self, args, deadline):
            if args[0] == 'rm':
                assert args == ['rm', '-f', identifier]
                self.present = False
                return identifier
            return identifier if self.present else ''

    assert dual_v1.verified_remove(Docker(), 'name', identifier, time.monotonic() + 1)


def test_missing_linux_bootstrap_constant_refused(monkeypatch):
    monkeypatch.delattr(socket, 'MSG_CMSG_CLOEXEC', raising=False)
    with pytest.raises(SlotError, match='atomic close-on-exec'):
        dual_v1_wire.recv_fd(None)


def test_missing_linux_peer_constant_refused(monkeypatch):
    monkeypatch.delattr(socket, 'SO_PEERCRED', raising=False)
    with pytest.raises(SlotError, match='peer credentials'):
        dual_v1_wire.peer(None)
