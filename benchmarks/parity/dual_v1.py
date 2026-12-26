"""Candidate dual V1 Docker recipe. Only fresh synthetic docs repositories.

The host owns the daemon, ledger, bootstrap and attempt groups. Each trusted
supervisor runs main.py. Every authorized model invocation gets a disposable
agent container with no controller or supervisor mounts. No production enable.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from benchmarks.parity import cgroup_fixture, sandbox, smoke_recipe
from benchmarks.parity.delivery_evidence import inspect_delivery
from benchmarks.parity.dual_v1_wire import (
    REPOS,
    RecipeSession,
    file_name,
    peer,
    read_json,
    send_fd,
    validate_request,
    write_json,
)
from benchmarks.parity.ecc_docker import (
    Docker,
    empty_group,
    inode,
    mount_rows,
    remaining,
    wait_empty,
)
from benchmarks.parity.host_worker import Reader
from opencode_pipeline import admission, hardening
from opencode_pipeline.multi_repo import Coordinator, Worker
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)
from opencode_pipeline.v3_host_controller import IpcController, IpcWorkerHandle
from opencode_pipeline.v3_host_ipc import HostSession

ROOT = cgroup_fixture.ROOT
PROC = Path('/proc')
UID = 1000
SOURCE = Path(__file__).resolve().parents[2]


def bind_arg(source: Path, target: str, *, writable: bool) -> list[str]:
    if source.resolve() != source or not source.is_dir() or any(ch in str(source) for ch in ',\n\r'):
        raise SlotError('invalid bind source')
    return ['--mount', f'type=bind,src={source},dst={target},bind-propagation=rprivate'
            + ('' if writable else ',readonly')]


def agent_command(image: str, name: str, group: Path, repo_dir: Path, inputs: Path, repo: str) -> list[str]:
    if repo not in REPOS or not sandbox._IMAGE.fullmatch(image) or not re.fullmatch(r'bench-[0-9a-f]{32}', name):
        raise SlotError('invalid agent identity')
    if repo_dir.name != repo or group.parent.parent != ROOT or not re.fullmatch(r'attempt-[0-9a-f]{32}', group.name):
        raise SlotError('invalid agent scope')
    args = ['create', '--name', name, '--pull=never', '--network=none', '--ipc=private',
            '--cgroupns=private', '--cgroup-parent', '/' + group.relative_to(ROOT).as_posix(),
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--user=1000:1000',
            '--pids-limit=256', '--memory=2g', '--memory-swap=2g', '--cpus=1',
            '--log-driver=local', '--log-opt=max-size=2m', '--log-opt=max-file=1',
            '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=512m',
            '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m']
    args += bind_arg(repo_dir, f'/data/{repo}', writable=True)
    args += bind_arg(inputs, '/agent-input', writable=False)
    return args + ['--env', 'PYTHONPATH=/agent-input:/app', '--env', 'PYTHONDONTWRITEBYTECODE=1',
                   '--entrypoint', 'python3', image, '/agent-input/entry.py', repo]


def inspect(docker: Docker, identifier: str, deadline: float) -> dict[str, Any]:
    result = json.loads(docker.invoke(['inspect', '--type=container', identifier], deadline))
    if not isinstance(result, list) or len(result) != 1 or result[0]['Id'] != identifier:
        raise SlotError('container identity not confirmed')
    row: dict[str, Any] = result[0]
    return row


def verify_container(info: dict[str, Any], image: str, parent: str, *, agent: bool,
                     mounts: dict[str, tuple[Path, bool]]) -> int:
    host, config, state = info['HostConfig'], info['Config'], info['State']
    if (info['Image'] != image or config['User'] != '1000:1000' or host['Privileged'] is not False
            or host['NetworkMode'] != 'none' or host['PidMode'] not in ('', 'private')
            or host['IpcMode'] != 'private' or host['CgroupnsMode'] != ('private' if agent else 'host')
            or host['CgroupParent'] != parent or host['ReadonlyRootfs'] is not True
            or host.get('CapAdd') or 'ALL' not in (host.get('CapDrop') or [])
            or not any(s in ('no-new-privileges', 'no-new-privileges=true', 'no-new-privileges:true')
                       for s in host.get('SecurityOpt') or [])
            or any('unconfined' in s for s in host.get('SecurityOpt') or [])
            or any(host.get(k) for k in ('Devices', 'DeviceRequests', 'PortBindings', 'GroupAdd', 'Links', 'VolumesFrom'))
            or host.get('RestartPolicy', {}).get('Name') not in ('no', '') or state['Running'] is not True):
        raise SlotError('container isolation differs from requested contract')
    env = dict(item.split('=', 1) for item in config.get('Env', []) if '=' in item)
    names = set(hardening.SECRET_ENV_VARS) | set(hardening.INTERNAL_SECRET_ENV_VARS) | set(hardening.suspect_secret_env_vars(env))
    if any(env.get(name) for name in names):
        raise SlotError('credential-like image environment refused')
    rows = info['Mounts']
    actual = {m['Destination']: (m['Source'], m['RW']) for m in rows if m['Type'] == 'bind'}
    expected = {key: (str(path), rw) for key, (path, rw) in mounts.items()}
    if (actual != expected or len({m['Destination'] for m in rows}) != len(rows)
            or any(m['Type'] != 'bind' and (m['Type'] != 'tmpfs' or m['Destination'] not in ('/tmp', '/home/node')) for m in rows)):
        raise SlotError('unexpected container mount')
    pid = state['Pid']
    if type(pid) is not int or pid <= 1:
        raise SlotError('invalid host PID')
    return pid


def verify_process(pid: int, parent: str, mounts: dict[str, tuple[Path, bool]], *, agent: bool,
                   supervisor_pid: int | None = None) -> dict[str, Any]:
    proc = PROC / str(pid)
    residence = (proc / 'cgroup').read_text().strip()
    if not residence.startswith('0::/') or '\n' in residence:
        raise SlotError('unified host cgroup required')
    cgroup_fixture.verify_residence(parent, residence[3:])
    raw = (proc / 'mountinfo').read_text()
    rows = mount_rows(raw)
    for target, (source, writable) in mounts.items():
        mounted = proc / 'root' / target.lstrip('/')
        if target not in rows or inode(mounted) != inode(source):
            raise SlotError('mount source not independently observed')
        if ('rw' in rows[target][1]) != writable or bool(os.statvfs(mounted).f_flag & os.ST_RDONLY) == writable:
            raise SlotError('mount mode differs')
    if 'ro' not in rows['/'][1]:
        raise SlotError('root filesystem is writable')
    if agent:
        if '/sys/fs/cgroup' not in rows or 'ro' not in rows['/sys/fs/cgroup'][1]:
            raise SlotError('agent cgroup control exposed')
        allowed_rw = set(mounts) | {'/tmp', '/home/node', '/dev', '/dev/pts', '/dev/shm', '/dev/mqueue',
                                    '/proc', '/etc/hosts', '/etc/hostname', '/etc/resolv.conf'}
        for point, (_, options, _) in rows.items():
            if any(point.startswith(target + '/') for target in (*mounts, '/sys/fs/cgroup')):
                raise SlotError('nested agent mount refused')
            if 'rw' in options and point not in allowed_rw and not point.startswith('/proc/'):
                raise SlotError('unexpected writable agent mount')
    for name in ('pid', 'mnt', 'net', 'ipc'):
        identity = inode(proc / 'ns' / name)
        if identity == inode(PROC / 'self/ns' / name) or (supervisor_pid is not None and identity == inode(PROC / str(supervisor_pid) / 'ns' / name)):
            raise SlotError('namespace shared with supervisor or host')
    if inode(proc / 'ns/time') != inode(PROC / 'self/ns/time'):
        raise SlotError('clock namespace differs from host')
    if agent and inode(proc / 'ns/cgroup') == inode(PROC / 'self/ns/cgroup'):
        raise SlotError('agent cgroup namespace not private')
    status = dict(line.split(':', 1) for line in (proc / 'status').read_text().splitlines() if ':' in line)
    if (status['Uid'].split() != ['1000'] * 4 or status['Gid'].split() != ['1000'] * 4
            or any(int(status[k], 16) != 0 for k in ('CapEff', 'CapPrm', 'CapBnd'))
            or status['NoNewPrivs'].strip() != '1' or status['Seccomp'].strip() != '2'
            or status['TracerPid'].strip() != '0'):
        raise SlotError('process privileges not independently confirmed')
    return {'pid': pid, 'residence': residence[3:], 'mountinfo_sha256': hashlib.sha256(raw.encode()).hexdigest()}


def copy_recipe_modules(directory: Path, *, agent: bool) -> None:
    package = directory / 'benchmarks' / 'parity'
    package.mkdir(parents=True, exist_ok=True)
    if agent:
        for folder in (directory, package.parent, package):
            folder.chmod(0o755)
    for init in (package.parent / '__init__.py', package / '__init__.py'):
        init.touch(exist_ok=True)
        if agent:
            init.chmod(0o444)
    for name in ('dual_v1_wire.py', 'fixture_provider.py'):
        shutil.copyfile(Path(__file__).with_name(name), package / name)
        if agent:
            (package / name).chmod(0o444)
    entry = directory / ('entry.py' if agent else 'dual_worker.py')
    shutil.copyfile(Path(__file__).with_name('dual_v1_agent.py' if agent else 'dual_v1_worker.py'), entry)
    if agent:
        entry.chmod(0o444)


def chown_tree(root: Path) -> None:
    for base, dirs, files in os.walk(root):
        for path in (Path(base), *(Path(base) / n for n in dirs + files)):
            if path.is_symlink():
                raise SlotError('symbolic recipe input')
            os.chown(path, UID, UID)


def verified_remove(docker: Docker, name: str, identifier: str | None, deadline: float) -> bool:
    # A timed-out create cannot be declared absent just from a momentary list.
    ids = docker.invoke(['container', 'ls', '-aq', '--no-trunc', '--filter', f'name=^/{name}$'], deadline).split()
    if identifier is None or ids not in ([], [identifier]):
        return False
    if ids:
        docker.invoke(['rm', '-f', identifier], deadline)
    return not docker.invoke(['container', 'ls', '-aq', '--no-trunc', '--filter', f'name=^/{name}$'], deadline).strip()


class Invocation:
    def __init__(self, worker: Handle, attempt: Attempt) -> None:
        self.worker = worker
        self.attempt = attempt
        self.group = worker.delegate / ('attempt-' + attempt.attempt_id)
        self.group.mkdir(mode=0o700)
        self.identity = inode(self.group)
        (self.group / 'cgroup.subtree_control').write_text('+cpu +memory +pids\n')
        self.name = 'bench-' + uuid.uuid4().hex
        self.identifier: str | None = None
        self.started = False
        self.revoked = False
        self.proof: dict[str, Any] = {}

    def pinned(self) -> None:
        self.worker.pinned()
        if self.group.resolve() != self.group or inode(self.group) != self.identity:
            raise SlotError('attempt cgroup replaced')

    def execute(self, deadline: float) -> None:
        if self.started or self.revoked:
            raise SlotError('attempt already used')
        self.pinned()
        worker = self.worker
        request = validate_request(read_json(worker.mailbox / file_name(self.attempt, 'request')), worker.repo)
        deadline = min(deadline, time.monotonic() + request['timeout'])
        inputs = worker.root / ('agent-' + self.attempt.attempt_id)
        inputs.mkdir(mode=0o755)
        copy_recipe_modules(inputs, agent=True)
        write_json(inputs / 'request.json', request)
        (inputs / 'request.json').chmod(0o444)
        repo_dir = worker.data / worker.repo
        self.started = True  # even a failed create may leave daemon-side state
        identifier = worker.docker.invoke(agent_command(worker.image, self.name, self.group, repo_dir, inputs, worker.repo), deadline).strip()
        if not re.fullmatch(r'[0-9a-f]{64}', identifier):
            raise SlotError('invalid agent container ID')
        self.identifier = identifier
        worker.docker.invoke(['start', identifier], deadline)
        parent = '/' + self.group.relative_to(ROOT).as_posix()
        mounts = {f'/data/{worker.repo}': (repo_dir, True), '/agent-input': (inputs, False)}
        pid = verify_container(inspect(worker.docker, identifier, deadline), worker.image, parent, agent=True, mounts=mounts)
        self.proof = verify_process(pid, parent, mounts, agent=True, supervisor_pid=worker.supervisor_pid)
        if worker.endpoint_inode is None:
            raise SlotError('supervisor capability identity missing')
        fd_targets = {os.readlink(fd) for fd in (PROC / str(pid) / 'fd').iterdir()}
        if f'socket:[{worker.endpoint_inode}]' in fd_targets:
            raise SlotError('supervisor endpoint inherited by agent')
        self.proof['supervisor_fd_absent_before_release'] = True
        self.pinned()
        (inputs / 'go').touch(exist_ok=False, mode=0o444)
        code = worker.docker.invoke(['wait', identifier], deadline).strip()
        if code != '0':
            raise SlotError('agent wrapper failed')
        result = json.loads(worker.docker.invoke(['logs', identifier], deadline))
        if (not isinstance(result, dict) or set(result) != {'code', 'out', 'err', 'events'}
                or type(result['code']) is not int or not isinstance(result['out'], str) or not isinstance(result['err'], str)
                or not isinstance(result['events'], list) or len(result['events']) > 128):
            raise SlotError('invalid agent result')
        # Diagnostic only. Never interpret an agent response as a cleanup proof.
        self.proof['provider_events'] = result.pop('events')
        reply = worker.mailbox / file_name(self.attempt, 'reply')
        write_json(reply, result)
        os.chown(reply, UID, UID)

    def stop(self, deadline: float) -> bool:
        if self.revoked:
            return True
        try:
            self.pinned()
            (self.group / 'cgroup.kill').write_text('1\n')
            wait_empty(self.group, deadline)
            if self.started and not verified_remove(self.worker.docker, self.name, self.identifier, deadline):
                return False
            self.pinned()
            wait_empty(self.group, deadline)
            if any(p.is_dir() for p in self.group.iterdir()):
                return False
            self.group.rmdir()
            self.revoked = True
            self.proof['recursive_populated'] = 0
            self.proof['removed'] = True
            return True
        except Exception:
            return False


class Handle:
    def __init__(self, docker: Docker, image: str, worker: Worker, lease: Lease, prepared: dict[str, Any]) -> None:
        self.docker, self.image, self.lease = docker, image, lease
        self.repo, self.data = worker.repo, worker.data
        self.root = worker.data.parent.parent
        self.mailbox = self.root / 'private'
        self.delegate = ROOT / worker.cgroup.lstrip('/')
        self.identity = inode(self.delegate)
        self.prepared = prepared
        self.name = prepared['launch']['argv'][2]
        self.identifier: str | None = None
        self.supervisor_pid: int | None = None
        self.endpoint_inode: int | None = None
        self.attempts: dict[str, Invocation] = {}
        self.started = False
        self.stopped = False
        self.proof: dict[str, Any] = {}

    def pinned(self) -> None:
        if self.delegate.resolve() != self.delegate or inode(self.delegate) != self.identity:
            raise SlotError('worker delegation replaced')

    def start(self, endpoint: socket.socket, deadline: float) -> None:
        if self.started:
            raise SlotError('worker launch replayed')
        self.pinned()
        driver, parent = cgroup_fixture.validate_host(self.delegate)
        if driver != 'cgroupfs':
            raise SlotError('candidate only supports rootful cgroupfs driver')
        self.started = True
        address = self.mailbox / 'bootstrap.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(str(address))
            os.chown(address, UID, UID)
            address.chmod(0o600)
            listener.listen(1)
            try:
                argv = list(self.prepared['launch']['argv'])
                marker = argv.index('--entrypoint')
                argv = argv[:marker] + ['--ipc=private', '--cgroupns=host', '--cgroup-parent', parent,
                                      '--env', f'BENCH_CGROUP_PATH={parent}']
                argv += bind_arg(self.delegate, '/sys/fs/cgroup', writable=True)
                argv += bind_arg(self.mailbox, '/dual-private', writable=True)
                argv += ['--entrypoint', 'python3', self.image, '/bench-input/dual_worker.py', self.repo,
                         self.prepared['launch']['commit'], 'smoke.md', self.lease.run_id,
                         str(self.lease.iid), str(deadline)]
                identifier = self.docker.invoke(argv, deadline).strip()
                if not re.fullmatch(r'[0-9a-f]{64}', identifier):
                    raise SlotError('invalid supervisor container ID')
                self.identifier = identifier
                self.docker.invoke(['start', identifier], deadline)
                mounts = {'/bench-input': (self.root / 'run/input', False), '/data': (self.data, True),
                          '/state': (self.root / 'run/state', True), '/dual-private': (self.mailbox, True),
                          '/sys/fs/cgroup': (self.delegate, True)}
                pid = verify_container(inspect(self.docker, identifier, deadline), self.image, parent, agent=False, mounts=mounts)
                listener.settimeout(min(15., remaining(deadline)))
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(min(5., remaining(deadline)))
                    child, uid, gid = peer(connection)
                    if uid != UID or gid != UID or child <= 1 or inode(PROC / str(child) / 'ns/pid') != inode(PROC / str(pid) / 'ns/pid'):
                        raise SlotError('bootstrap peer does not belong to supervisor')
                    self.proof = verify_process(child, parent, mounts, agent=False)
                    self.supervisor_pid = child
                    for name in ('main.py', 'opencode_pipeline/host_slots.py', 'opencode_pipeline/v3_host_ipc.py',
                                 'opencode_pipeline/v3_host_controller.py',
                                 'opencode_pipeline/opencode_runner.py'):
                        if hashlib.sha256((PROC / str(child) / 'root/app' / name).read_bytes()).digest() != hashlib.sha256((SOURCE / name).read_bytes()).digest():
                            raise SlotError('supervisor image does not match reviewed source')
                    self.endpoint_inode = os.fstat(endpoint.fileno()).st_ino
                    send_fd(connection, endpoint)
            finally:
                address.unlink(missing_ok=True)

    def register(self, attempt: Attempt, deadline: float) -> None:
        remaining(deadline)
        if attempt.run_id != self.lease.run_id or attempt.attempt_id in self.attempts:
            raise SlotError('foreign or duplicate attempt')
        file_name(attempt, 'request')  # validate before constructing a cgroup path
        self.pinned()
        self.attempts[attempt.attempt_id] = Invocation(self, attempt)

    def execute(self, attempt: Attempt, deadline: float) -> None:
        if attempt.run_id != self.lease.run_id or attempt.attempt_id not in self.attempts:
            raise SlotError('unknown attempt')
        self.attempts[attempt.attempt_id].execute(deadline)

    def revoke_and_verify(self, attempt: Attempt, deadline: float) -> bool:
        if attempt.run_id != self.lease.run_id or attempt.attempt_id not in self.attempts:
            return False
        return self.attempts[attempt.attempt_id].stop(deadline)

    def wait(self, deadline: float) -> int:
        if self.identifier is None:
            raise SlotError('supervisor not identified')
        value = self.docker.invoke(['wait', self.identifier], deadline).strip()
        if not value.isdecimal():
            raise SlotError('supervisor exit status unavailable')
        return int(value)

    def stop(self, deadline: float) -> bool:
        if self.stopped:
            return True
        if not self.started:
            return True
        try:
            self.pinned()
            (self.delegate / 'cgroup.kill').write_text('1\n')
            wait_empty(self.delegate, deadline)
            results = [a.stop(deadline) for a in self.attempts.values()]
            removed = verified_remove(self.docker, self.name, self.identifier, deadline)
            self.pinned()
            self.stopped = all(results) and removed and empty_group(self.delegate) and not any(p.is_dir() for p in self.delegate.iterdir())
            return self.stopped
        except Exception:
            return False


class Backend:
    def __init__(self, docker: Docker, image: str, prepared: dict[str, dict[str, Any]]) -> None:
        self.docker, self.image, self.prepared = docker, image, prepared
        self.handles: dict[str, Handle] = {}

    def prepare_ipc(self, worker: Worker, lease: Lease) -> Handle:
        if worker.repo != lease.repo or worker.repo not in self.prepared or worker.repo in self.handles:
            raise SlotError('invalid or repeated synthetic worker')
        handle = Handle(self.docker, self.image, worker, lease, self.prepared[worker.repo])
        self.handles[worker.repo] = handle
        return handle


class Controller(IpcController):
    def session(self, host: socket.socket, lease: Lease, handle: IpcWorkerHandle, deadline: float) -> HostSession:
        if not isinstance(handle, Handle):
            raise SlotError('dedicated recipe handle required')
        return RecipeSession(host, self.coordinator.slots, lease, handle, deadline, executor=handle)


def run_recipe(root: Path, image: str, delegates: tuple[Path, Path], timeout: int) -> dict[str, Any]:
    if os.geteuid() != 0 or not 1 <= timeout <= 3600 or root.resolve() != root or not sandbox._IMAGE.fullmatch(image):
        raise SlotError('dedicated rootful offline recipe required')
    if delegates[0] == delegates[1] or len(os.fsencode(root / '0/private/bootstrap.sock')) >= 104:
        raise SlotError('distinct delegates and short recipe path required')
    sandbox._separate(root, SOURCE, *delegates)
    fd = os.open('/run/lock/opencode-ecc-recipe.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise SlotError('private host lock required')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for group in delegates:
            if cgroup_fixture.validate_host(group)[0] != 'cgroupfs':
                raise SlotError('cgroupfs only in this candidate')
        root.mkdir(mode=0o700, exist_ok=False)
        config = root / 'docker-config'
        config.mkdir(mode=0o700)
        docker = Docker(config)
        daemon = json.loads(docker.invoke(['info', '--format', '{{json .}}'], time.monotonic() + 15))
        if daemon.get('CgroupDriver') != 'cgroupfs' or str(daemon.get('CgroupVersion')) != '2' or any('rootless' in s or 'userns' in s for s in daemon.get('SecurityOptions', [])):
            raise SlotError('local rootful cgroupfs v2 daemon required')
        registry = root / 'registry'
        registry.mkdir(mode=0o700)
        slots = Slots(registry, SlotPolicy('fixture-only', REPOS, 2, 1))
        slots.initialize()
        prepared: dict[str, dict[str, Any]] = {}
        workers: list[Worker] = []
        for i, (repo, delegate) in enumerate(zip(REPOS, delegates, strict=True)):
            folder = root / str(i)
            prepared[repo] = smoke_recipe.prepare(folder, image, repo=repo)
            private = folder / 'private'
            private.mkdir(mode=0o700)
            cache = folder / 'cache'
            cache.mkdir(mode=0o700)
            copy_recipe_modules(folder / 'run/input', agent=False)
            for path in (folder / 'run/input', folder / 'run/data', folder / 'run/state', private):
                chown_tree(path)
            workers.append(Worker(repo, folder / 'run/data', folder / 'run/state', cache,
                                  f'fixture-agent-{i}', f'fixture-net-{i}', '/' + delegate.name))
        ctx = admission.AdmissionContext(Reader(), 'fixture-only', ('fixture-author',), ('fixture-author',), supported_repos=frozenset(REPOS))
        backend = Backend(docker, image, prepared)
        controller = Controller(Coordinator(slots, workers, ctx), backend)
        deadline = time.monotonic() + timeout
        report: dict[str, Any] = {'schema': 'v2-l13-dual-v1/v1', 'synthetic': True, 'campaign_admissible': False,
                                 'smoke_passed': False, 'workers': {}}
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(controller.run, Lease(f'fixture-{i}', repo, i), deadline) for i, repo in enumerate(REPOS, 1)]
                for i, (repo, future) in enumerate(zip(REPOS, futures, strict=True)):
                    record: dict[str, Any] = {}
                    report['workers'][repo] = record
                    try:
                        record['exit'] = future.result(timeout=remaining(deadline + 15))
                        folder = root / str(i)
                        history = read_json(folder / 'run/state/.pipeline-history.jsonl')
                        manifest = prepared[repo]['manifest']
                        record['delivery'] = inspect_delivery(manifest, folder / 'corpus', prepared[repo]['launch']['repetition_id'],
                                                              folder / 'source', repo, folder / 'run/data', folder / 'run/state', history['run_id'])
                    except Exception as exc:
                        record['error_type'] = type(exc).__name__
            for repo, handle in backend.handles.items():
                report['workers'][repo]['cleanup'] = handle.stopped
                report['workers'][repo]['attempts'] = [a.proof for a in handle.attempts.values()]
            report['slots'] = slots.counts()
            report['smoke_passed'] = (slots.counts() == (0, 0, 0) and len(backend.handles) == 2 and all(
                r.get('exit') == 0 and r.get('cleanup') is True and r.get('delivery', {}).get('content_replay', {}).get('criteria_passed') is True
                and all(a.get('removed') is True and a.get('recursive_populated') == 0 for a in r.get('attempts', []))
                and any(e.get('model') == 'dev' and e.get('status') == 200 for a in r.get('attempts', [])
                        for e in a.get('provider_events', []) if isinstance(e, dict)) for r in report['workers'].values()))
            return report
        finally:
            (root / 'dual-v1.json').write_text(json.dumps(report, indent=2) + '\n')
    finally:
        os.close(fd)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--image', required=True)
    parser.add_argument('--backend-delegate', required=True, type=Path)
    parser.add_argument('--frontend-delegate', required=True, type=Path)
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--execute-synthetic', action='store_true', required=True)
    args = parser.parse_args()
    report = run_recipe(args.out.absolute(), args.image, (args.backend_delegate, args.frontend_delegate), args.timeout)
    if report['smoke_passed'] is not True:
        raise SystemExit('dual V1 smoke failed; production remains disabled')


if __name__ == '__main__':
    main()
