"""Offline-only Docker implementation of the candidate ECC AuditBackend.

Host observations, not agent output, authorize the isolation evidence. Requires
an explicitly reviewed local image, dedicated rootful Linux daemon, two fresh
bounded delegates, and a synthetic repository created by this recipe only.
Never connected to run_ecc_checks; no production model or credentials accepted.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import selectors
import shutil
import stat
import subprocess
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

from benchmarks.parity import cgroup_fixture, sandbox
from opencode_pipeline import ecc
from opencode_pipeline.ecc_parallel import AuditEvidence
from opencode_pipeline.ecc_parallel_supervisor import AuditReceipt, AuditRequest
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)
from scripts.safe_git import _bounded_git

MODEL = 'bench-fixture/review'
ROOT = Path('/sys/fs/cgroup')
PROC = Path('/proc')
MAX_WIRE = 2 * 1024 * 1024
MAX_OUTPUT = 256 * 1024
WITNESS = re.compile(r'opencode-pipeline\.[0-9]+\.[0-9]+\Z')


def remaining(deadline: float) -> float:
    value = deadline - time.monotonic()
    if not math.isfinite(value) or value <= 0:
        raise TimeoutError('audit deadline elapsed')
    return value


def fingerprint(root: Path) -> str:
    """Bounded synthetic snapshot including .git, no links or special files."""
    digest = hashlib.sha256()
    total = 0
    count = 0
    if root.resolve() != root or not root.is_dir():
        raise ValueError('canonical snapshot directory required')

    def fail_walk(exc: OSError) -> None:
        raise exc

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=fail_walk):
        dirs.sort()
        files.sort()
        for name in sorted(dirs + files):
            path = Path(folder) / name
            st = path.lstat()
            count += 1
            if count > 10000 or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise ValueError('unsupported snapshot entry')
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
                if total > 32 * 1024 * 1024 or st.st_nlink != 1:
                    raise ValueError('snapshot size or hardlink refused')
            digest.update(json.dumps([path.relative_to(root).as_posix(), st.st_mode & 0o7777,
                                      st.st_size if stat.S_ISREG(st.st_mode) else None],
                                     ensure_ascii=True).encode() + b'\0')
            if stat.S_ISREG(st.st_mode):
                digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def inode(path: Path) -> tuple[int, int]:
    st = path.stat()
    return st.st_dev, st.st_ino


def mount_rows(text: str) -> dict[str, tuple[str, set[str], str]]:
    rows: dict[str, tuple[str, set[str], str]] = {}
    for line in text.splitlines():
        left, sep, right = line.partition(' - ')
        a, b = left.split(), right.split()
        if not sep or len(a) < 6 or len(b) < 3:
            raise ValueError('invalid mountinfo')
        point = a[4]
        if point in rows:
            raise ValueError('ambiguous stacked mount')
        rows[point] = (a[3], set(a[5].split(',')), b[0])
    return rows


def verify_mounts(text: str, expected: str) -> None:
    rows = mount_rows(text)
    for target in ('/', '/audit-repo', '/audit-code'):
        if target not in rows or 'ro' not in rows[target][1]:
            raise ValueError('read-only mount not observed: ' + target)
    writable = {'/tmp', '/home/node', '/sys/fs/cgroup', '/dev', '/dev/pts', '/dev/shm',
                '/dev/mqueue', '/proc', '/etc/hosts', '/etc/hostname', '/etc/resolv.conf'}
    for point, (_, options, _) in rows.items():
        if point.startswith(('/audit-repo/', '/audit-code/', '/sys/fs/cgroup/')):
            raise ValueError('nested mount not permitted in protected tree')
        if 'rw' in options and point not in writable and not point.startswith('/proc/'):
            raise ValueError('unexpected writable mount: ' + point)
    if cgroup_fixture.mount_root(text, ROOT) != expected:
        raise ValueError('wrong delegated cgroup mount')


def verify_container(info: dict[str, Any], image: str, parent: str,
                     repo: Path, code: Path, delegate: Path) -> int:
    host, config, state = info['HostConfig'], info['Config'], info['State']
    if (info['Image'] != image or config['User'] != '1000:1000' or host['Privileged']
            or host['NetworkMode'] != 'none' or host['PidMode'] not in ('', 'private')
            or host['IpcMode'] != 'private' or host['CgroupnsMode'] != 'host'
            or host['CgroupParent'] != parent or host['ReadonlyRootfs'] is not True
            or host.get('CapAdd') or 'ALL' not in (host.get('CapDrop') or [])
            or not any(s in ('no-new-privileges', 'no-new-privileges=true', 'no-new-privileges:true')
                       for s in host.get('SecurityOpt') or [])
            or host.get('Devices') or host.get('DeviceRequests') or host.get('PortBindings')
            or host.get('GroupAdd') or host.get('Links') or host.get('VolumesFrom')
            or any('unconfined' in option for option in host.get('SecurityOpt') or [])
            or host.get('RestartPolicy', {}).get('Name') not in ('no', '')
            or state['Running'] is not True):
        raise ValueError('Docker security contract differs from requested isolation')
    expected = {'/audit-repo': (str(repo), False), '/audit-code': (str(code), False),
                '/sys/fs/cgroup': (str(delegate), True)}
    mounts = info['Mounts']
    actual = {m['Destination']: (m['Source'], m['RW']) for m in mounts if m['Type'] == 'bind'}
    tmpfs = [m for m in mounts if m['Type'] == 'tmpfs']
    if (actual != expected or len(mounts) != len(expected) + len(tmpfs)
            or any(m['Destination'] not in ('/tmp', '/home/node') for m in tmpfs)
            or len({m['Destination'] for m in mounts}) != len(mounts)):
        raise ValueError('unexpected Docker mount')
    pid = state['Pid']
    if type(pid) is not int or pid <= 1:
        raise ValueError('missing host PID')
    return pid


def verify_pid(pid: int, repo: Path, code: Path, delegate: Path, expected: str) -> dict[str, object]:
    proc = PROC / str(pid)
    mountinfo = (proc / 'mountinfo').read_text()
    verify_mounts(mountinfo, expected)
    residence = (proc / 'cgroup').read_text().strip()
    if not residence.startswith('0::/') or '\n' in residence:
        raise ValueError('unified cgroup membership required')
    cgroup_fixture.verify_residence(expected, residence[3:])
    for target, source in [('audit-repo', repo), ('audit-repo/.git', repo / '.git'),
                           ('audit-code', code), ('sys/fs/cgroup', delegate)]:
        if inode(proc / 'root' / target) != inode(source):
            raise ValueError('mounted inode differs from inspected source')
    for target in ('audit-repo', 'audit-repo/.git', 'audit-code'):
        if not os.statvfs(proc / 'root' / target).f_flag & os.ST_RDONLY:
            raise ValueError('host statvfs did not confirm read-only mount')
    for ns in ('pid', 'net', 'mnt'):
        if inode(proc / 'ns' / ns) == inode(PROC / 'self/ns' / ns):
            raise ValueError('host namespace exposed: ' + ns)
    if inode(proc / 'ns/time') != inode(PROC / 'self/ns/time'):
        raise ValueError('monotonic clock namespace differs')
    status = dict(line.split(':', 1) for line in (proc / 'status').read_text().splitlines() if ':' in line)
    if (status['Uid'].split() != ['1000'] * 4
            or any(int(status[key], 16) != 0 for key in ('CapEff', 'CapPrm', 'CapBnd'))
            or status['NoNewPrivs'].strip() != '1' or status['TracerPid'].strip() != '0'
            or status['Seccomp'].strip() != '2'):
        raise ValueError('worker process security attributes not observed')
    return {'host_pid': pid, 'mountinfo_sha256': hashlib.sha256(mountinfo.encode()).hexdigest(),
            'residence': residence[3:], 'repo_inode': inode(repo), 'delegate_inode': inode(delegate)}


def verify_image_code(pid: int) -> dict[str, str]:
    if ecc.__file__ is None:
        raise ValueError('local ECC module identity unavailable')
    local = Path(ecc.__file__).resolve().parent
    remote = PROC / str(pid) / 'root/app/opencode_pipeline'
    result: dict[str, str] = {}
    for name in ('ecc.py', 'ecc_parallel.py', 'ecc_parallel_worker.py', 'ecc_parallel_supervisor.py',
                 'opencode_runner.py', 'cgroups.py', 'procgroup.py', 'hardening.py', 'config.py',
                 'budgets.py', 'origin_runtime.py'):
        expected = hashlib.sha256((local / name).read_bytes()).hexdigest()
        candidate = remote / name
        if candidate.stat().st_size > 2 * 1024 * 1024 or hashlib.sha256(candidate.read_bytes()).hexdigest() != expected:
            raise ValueError('reviewed source does not match local image: ' + name)
        result[name] = expected
    return result


def empty_group(group: Path) -> bool:
    # cgroup.events populated is recursive (not just direct cgroup.procs).
    return ('populated 0' in (group / 'cgroup.events').read_text().splitlines()
            and not (group / 'cgroup.procs').read_text().strip())


def wait_empty(group: Path, deadline: float) -> None:
    while not empty_group(group):
        time.sleep(min(0.05, remaining(deadline)))
    remaining(deadline)


def kill_witness(delegate: Path, expected: str, group_name: str, deadline: float,
                 worker_pid: int) -> dict[str, object]:
    if not WITNESS.fullmatch(group_name):
        raise ValueError('invalid witness group name')
    group = delegate / group_name
    if group.resolve() != group or not group.is_dir():
        raise ValueError('witness group absent')
    members = (group / 'cgroup.procs').read_text().split()
    if len(members) != 1 or not members[0].isdecimal():
        raise ValueError('expected exactly one detached witness')
    pid = int(members[0])
    proc = PROC / str(pid)
    if ((proc / 'cgroup').read_text().strip() != '0::' + expected + '/' + group_name
            or os.getsid(pid) != pid):
        raise ValueError('host did not observe detached witness in cgroup')
    # Linux stat field 22: stable start time; PID reuse is not a survivor.
    fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    if int(fields[1]) != worker_pid or inode(proc / 'ns/pid') != inode(PROC / str(worker_pid) / 'ns/pid'):
        raise ValueError('witness does not belong to this worker')
    start = fields[19]
    (group / 'cgroup.kill').write_text('1\n', encoding='ascii')
    # Worker reaps the witness and can remove its now-empty group. If it
    # disappears, the kernel necessarily found no live tasks in that group.
    while True:
        try:
            group_empty = empty_group(group)
        except FileNotFoundError:
            if group.exists():
                raise
            group_empty = True
        try:
            alive = (proc / 'stat').read_text().rsplit(')', 1)[1].split()[19] == start
        except FileNotFoundError:
            alive = False
        if group_empty and not alive:
            break
        time.sleep(min(0.05, remaining(deadline)))
    remaining(deadline)
    return {'host_pid': pid, 'start_ticks': start, 'session_leader': True,
            'group': group_name, 'kernel_kill': True, 'reaped': True}


def command(image: str, name: str, repo: Path, code: Path, delegate: Path, parent: str) -> list[str]:
    if not sandbox._IMAGE.fullmatch(image) or not re.fullmatch(r'bench-ecc-[0-9a-f]{32}', name):
        raise ValueError('immutable local image and unique name required')
    args = ['create', '--name', name, '--pull=never', '--network=none', '--ipc=private',
            '--cgroupns=host', '--cgroup-parent', parent, '--read-only', '--cap-drop=ALL',
            '--security-opt=no-new-privileges', '--user=1000:1000', '--interactive',
            '--pids-limit=512', '--memory=4g', '--memory-swap=4g', '--cpus=2', '--log-driver=none',
            '--tmpfs', '/tmp:rw,exec,nosuid,nodev,size=1g',
            '--tmpfs', '/home/node:rw,exec,nosuid,nodev,uid=1000,gid=1000,mode=0700,size=512m']
    for path, target, ro in [(repo, '/audit-repo', True), (code, '/audit-code', True),
                             (delegate, '/sys/fs/cgroup', False)]:
        if path.resolve() != path or any(c in str(path) for c in ',\n\r'):
            raise ValueError('unsafe mount path')
        args += ['--mount', f'type=bind,src={path},dst={target},bind-propagation=rprivate'
                 + (',readonly' if ro else '')]
    for key, val in {'PYTHONPATH': '/audit-code:/app', 'PYTHONDONTWRITEBYTECODE': '1',
                     'OPENCODE_RUNTIME': 'v1', 'AGENT_RUNNER_URL': '', 'GITLAB_TOKEN': '',
                     'TELEGRAM_BOT_TOKEN': '', 'PIPELINE_CGROUP_ROOT': '/sys/fs/cgroup',
                     'PIPELINE_CGROUP_REQUIRED': 'true', 'PIPELINE_CGROUP_KILL': 'true',
                     'ALLOW_UNPROTECTED_PROC': 'false', 'ECC_ENABLED': 'true',
                     'ECC_PARALLEL_AUDITS': 'false', 'AGENT_PERMISSIONS_ENABLED': 'true',
                     'AGENT_ALLOW_GIT_WRITE': 'false', 'PIPELINE_GIT_HOOKS': 'false',
                     'ORIGIN_BUDGET': 'off', 'ADMISSION_GUARD': 'off', 'SECURITY_PROFILE': 'production'}.items():
        args += ['--env', f'{key}={val}']
    return args + ['--entrypoint', 'python3', image, '/audit-code/entry.py']


class Docker:
    def __init__(self, config: Path) -> None:
        binary = shutil.which('docker', path=os.defpath)
        if binary is None:
            raise ValueError('local Docker CLI unavailable')
        self.prefix = [binary, '--host', 'unix:///var/run/docker.sock', '--config', str(config)]
        self.env = {'PATH': os.defpath, 'LC_ALL': 'C'}

    def invoke(self, args: list[str], deadline: float) -> str:
        remaining(deadline)
        proc = subprocess.Popen(self.prefix + args, env=self.env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        output = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    if not selector.select(remaining(deadline)):
                        raise TimeoutError('Docker response timeout')
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > MAX_WIRE:
                        raise ValueError('Docker response too large')
            if proc.wait(timeout=remaining(deadline)) != 0:
                raise ValueError('Docker operation failed: ' + args[0])
            return output.decode('utf-8')
        finally:
            if proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    pass
            proc.stdout.close()

    def attach(self, name: str) -> subprocess.Popen[bytes]:
        return subprocess.Popen(self.prefix + ['start', '-ai', name], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)


class Handle:
    def __init__(self, docker: Docker, image: str, request: AuditRequest, repo: Path,
                 code: Path, delegate: Path, parent: str, expected: str) -> None:
        self.docker, self.image, self.request = docker, image, request
        self.repo, self.code, self.delegate = repo, code, delegate
        self.parent, self.expected = parent, expected
        self.name = 'bench-ecc-' + uuid.uuid4().hex
        self.identity = inode(delegate)
        self.before = fingerprint(repo)
        self.code_before = fingerprint(code)
        self.proc: subprocess.Popen[bytes] | None = None
        self.buffer = bytearray()
        self.started = False
        self.stopped = False
        self.mount_verified = False
        self.witness_verified = False
        self.created_id: str | None = None
        self.host_pid: int | None = None
        self.host_proof: dict[str, object] = {}
        self.released_at: float | None = None
        self.witness_proof: dict[str, object] = {}
        self.cleanup_proof: dict[str, object] = {}

    def _pinned(self) -> None:
        if (self.delegate.resolve() != self.delegate or inode(self.delegate) != self.identity
                or cgroup_fixture.mount_root((PROC / 'self/mountinfo').read_text(), ROOT) != '/'):
            raise ValueError('delegation identity changed; do not kill')
        cgroup_fixture.parent_identity(self.delegate)

    def _line(self, deadline: float) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdout is not None
        with selectors.DefaultSelector() as selector:
            selector.register(self.proc.stdout, selectors.EVENT_READ)
            while b'\n' not in self.buffer:
                if not selector.select(remaining(deadline)):
                    raise TimeoutError('worker response timeout')
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk:
                    raise ValueError('worker response missing')
                self.buffer.extend(chunk)
                if len(self.buffer) > MAX_WIRE:
                    raise ValueError('worker response too large')
        line, _, tail = self.buffer.partition(b'\n')
        self.buffer = bytearray(tail)
        result: object = json.loads(line)
        if not isinstance(result, dict):
            raise ValueError('invalid worker response')
        return result

    def _send(self, data: bytes) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        # Fixed bounded messages below PIPE_BUF. No arbitrary prompt/secret.
        if len(data) > 4096:
            raise ValueError('oversized worker request')
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def start(self) -> None:
        if self.started:
            raise ValueError('audit cannot be replayed')
        self._pinned()
        cgroup_fixture.validate_host(self.delegate)
        self.started = True  # includes partial Docker creation
        deadline = self.request.deadline
        identifier = self.docker.invoke(command(self.image, self.name, self.repo, self.code,
                                              self.delegate, self.parent), deadline).strip()
        if not re.fullmatch(r'[0-9a-f]{64}', identifier):
            raise ValueError('invalid container identity')
        self.created_id = identifier
        self.proc = self.docker.attach(self.name)
        while True:
            info = json.loads(self.docker.invoke(['inspect', '--type=container', self.name], deadline))[0]
            if info['Id'] != identifier:
                raise ValueError('container identity changed')
            if info['State']['Running']:
                break
            if self.proc.poll() is not None:
                raise ValueError('worker failed before verification')
            time.sleep(min(0.05, remaining(deadline)))
        pid = verify_container(info, self.image, self.parent, self.repo, self.code, self.delegate)
        self.host_pid = pid
        self._pinned()
        verify_pid(pid, self.repo, self.code, self.delegate, self.expected)
        image_code = verify_image_code(pid)
        self.mount_verified = True
        self._send(b'PROBE\n')
        probe = self._line(deadline)
        if set(probe) != {'witness_group'} or not isinstance(probe['witness_group'], str):
            raise ValueError('invalid witness hint')
        self._pinned()
        # Independent observation after the worker hardened its own /proc.
        self.host_proof = verify_pid(pid, self.repo, self.code, self.delegate, self.expected)
        self.host_proof['critical_image_sha256'] = image_code
        if (PROC / str(pid) / 'fd').stat().st_uid != 0:
            raise ValueError('worker /proc fd channel is not root-owned')
        self.witness_proof = kill_witness(self.delegate, self.expected, probe['witness_group'], deadline, pid)
        self.witness_verified = True
        if fingerprint(self.repo) != self.before or fingerprint(self.code) != self.code_before:
            raise ValueError('snapshot changed during preflight')
        req = self.request
        self.released_at = time.monotonic()
        self._send(json.dumps({'job_id': req.job_id, 'phase': req.phase, 'model': req.model,
                               'snapshot': asdict(req.snapshot), 'command': req.command,
                               'deadline': req.deadline}).encode() + b'\n')

    def collect(self, deadline: float) -> AuditReceipt | None:
        if (not self.mount_verified or not self.witness_verified or self.proc is None
                or self.released_at is None):
            return None
        data = self._line(deadline)
        if (set(data) != {'job_id', 'model', 'duration_sec', 'exit_code', 'output'}
                or data['job_id'] != self.request.job_id or data['model'] != self.request.model
                or type(data['exit_code']) is not int or type(data['duration_sec']) not in (int, float)
                or not math.isfinite(data['duration_sec']) or data['duration_sec'] < 0
                or not isinstance(data['output'], str) or len(data['output'].encode()) > MAX_OUTPUT):
            return None
        if self.proc.wait(timeout=remaining(deadline)) != 0:
            return None
        if data['duration_sec'] > time.monotonic() - self.released_at + 0.01:
            return None
        if self.buffer or self.proc.stdout is None:
            return None
        os.set_blocking(self.proc.stdout.fileno(), False)
        if os.read(self.proc.stdout.fileno(), 1):
            return None
        if not self.stop(deadline):
            return None
        unchanged = fingerprint(self.repo) == self.before and fingerprint(self.code) == self.code_before
        evidence = AuditEvidence(self.request.phase, self.request.snapshot, data['exit_code'], data['output'],
                                 self.mount_verified, self.stopped, not unchanged)
        return AuditReceipt(self.request.job_id, self.request.model, 1, float(data['duration_sec']), evidence)

    def stop(self, deadline: float) -> bool:
        if self.stopped:
            return True
        if not self.started:
            return True
        try:
            self._pinned()
            # Never kill a different or substituted subtree. No host PID kill.
            (self.delegate / 'cgroup.kill').write_text('1\n', encoding='ascii')
            wait_empty(self.delegate, deadline)
            # Exact name filter; a successful list is required, not a failing inspect.
            ids = self.docker.invoke(['container', 'ls', '-aq', '--no-trunc', '--filter',
                                    f'name=^/{self.name}$'], deadline).split()
            if ids:
                if len(ids) != 1 or (self.created_id is not None and ids[0] != self.created_id):
                    return False
                self.docker.invoke(['rm', '-f', ids[0]], deadline)
            if self.docker.invoke(['container', 'ls', '-aq', '--no-trunc', '--filter',
                                 f'name=^/{self.name}$'], deadline).strip():
                return False
            self._pinned()
            wait_empty(self.delegate, deadline)
            if self.created_id is None:
                return False  # create may have completed late at the daemon
            self.cleanup_proof = {'recursive_populated': 0, 'docker_name_absent': True,
                                  'delegate_inode': self.identity}
            self.stopped = True
            return True
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        finally:
            if self.proc is not None:
                if self.proc.poll() is None:
                    self.proc.kill()  # Docker CLI only; never evidence of agent termination.
                try:
                    self.proc.wait(timeout=max(0.01, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
                for stream in (self.proc.stdin, self.proc.stdout):
                    if stream is not None:
                        stream.close()


class Backend:
    """Concrete two-handle candidate for synthetic requests only."""
    def __init__(self, root: Path, image: str, delegates: tuple[Path, Path]) -> None:
        if delegates[0] == delegates[1] or inode(delegates[0]) == inode(delegates[1]):
            raise ValueError('two distinct dedicated cgroups required')
        if (not sandbox._IMAGE.fullmatch(image) or os.geteuid() != 0
                or root.resolve() != root or root.stat().st_uid != 0
                or root.stat().st_mode & 0o077 or any(root.iterdir())):
            raise ValueError('fresh root-owned private recipe directory required')
        self.root, self.image = root, image
        # Fail before Docker if either delegate is not a real, bounded, empty host subtree.
        for delegate in delegates:
            cgroup_fixture.validate_host(delegate)
        self.source, self.snapshot = synthetic_source(root)
        self.source_hash = fingerprint(self.source)
        self.parents = dict(zip(('security', 'review'), delegates, strict=True))
        self.handles: dict[str, Handle] = {}
        config = root / 'docker-config'
        config.mkdir(mode=0o700)
        self.docker = Docker(config)
        info = json.loads(self.docker.invoke(['info', '--format', '{{json .}}'], time.monotonic() + 10))
        driver = info.get('CgroupDriver')
        if (driver not in ('systemd', 'cgroupfs') or str(info.get('CgroupVersion')) != '2'
                or any('rootless' in str(option) for option in info.get('SecurityOptions') or [])):
            raise ValueError('rootful Docker with cgroup v2 required')
        self.driver = str(driver)
        self.code = root / 'code'
        package = self.code / 'benchmarks/parity'
        package.mkdir(parents=True)
        (package.parent / '__init__.py').touch()
        (package / '__init__.py').touch()
        shutil.copyfile(Path(__file__).with_name('fixture_provider.py'), package / 'fixture_provider.py')
        shutil.copyfile(Path(__file__).with_name('ecc_docker_entry.py'), self.code / 'entry.py')

    def prepare(self, request: AuditRequest) -> Handle:
        if (request.phase in self.handles or request.phase not in self.parents or request.model != MODEL
                or request.snapshot != self.snapshot or not re.fullmatch(r'[0-9a-f]{32}', request.job_id)
                or request.prompt != (ecc.SECURITY_PROMPT if request.phase == 'security' else ecc.REVIEW_PROMPT)
                or request.command not in (None, ecc.ECC_SECURITY_COMMAND if request.phase == 'security'
                                           else ecc.ECC_REVIEW_COMMAND)
                or fingerprint(self.source) != self.source_hash):
            raise ValueError('only matching synthetic audit requests permitted')
        delegate = self.parents[request.phase]
        driver, expected = cgroup_fixture.validate_host(delegate)
        if driver != self.driver:
            raise ValueError('Docker cgroup driver mismatch')
        parent = delegate.name if driver == 'systemd' else expected
        repo = self.root / request.phase
        shutil.copytree(self.source, repo)
        if fingerprint(repo) != self.source_hash:
            raise ValueError('snapshot copy differs')
        # Git ownership inside the container. No untrusted host processes under
        # UID 1000: the operator's parent directory stays root-owned mode 0700.
        for path in [repo, *repo.rglob('*')]:
            os.chown(path, 1000, 1000)
        handle = Handle(self.docker, self.image, request, repo, self.code, delegate, parent, expected)
        self.handles[request.phase] = handle
        return handle


def synthetic_source(root: Path) -> tuple[Path, ecc._Snapshot]:
    source = root / 'source'
    source.mkdir(mode=0o755)
    _bounded_git(('init',), source)
    _bounded_git(('symbolic-ref', 'HEAD', 'refs/heads/main'), source)
    (source / 'result.txt').write_text('Synthetic ECC fixture only.\n')
    _bounded_git(('add', '--', 'result.txt'), source)
    _bounded_git(('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                  'commit', '-m', 'synthetic audit tree'), source)
    return source, ecc._Snapshot(_bounded_git(('write-tree',), source).strip(),
                                 _bounded_git(('rev-parse', 'HEAD'), source).strip(), 'main')


def run_recipe(root: Path, image: str, delegates: tuple[Path, Path], timeout: int) -> dict[str, Any]:
    if (os.geteuid() != 0 or root.resolve() != root or not sandbox._IMAGE.fullmatch(image)
            or not 1 <= timeout <= 900):
        raise ValueError('dedicated rootful Linux operator and bounded synthetic recipe required')
    sandbox._separate(root, Path(__file__).resolve().parents[2])
    # Exclusive cooperating host recipe lock; never share a delegate with other jobs.
    fd = os.open('/run/lock/opencode-ecc-recipe.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lock_stat = os.fstat(fd)
        if not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != 0 or lock_stat.st_mode & 0o077:
            raise ValueError('root-owned private recipe lock required')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        root.mkdir(mode=0o700, exist_ok=False)
        report: dict[str, Any] = {'schema': 'ecc-docker-smoke/v1', 'synthetic': True,
                                 'campaign_admissible': False, 'smoke_passed': False, 'audits': {},
                                 'stage': 'preflight', 'image': image}
        receipts: list[AuditReceipt] = []
        backend: Backend | None = None
        slots: Slots | None = None
        lease = Lease('ecc-fixture', 'ecc-fixture', 1)
        claimed = False
        tickets: dict[str, Attempt] = {}
        try:
            # Backend demands an empty recipe root at construction.
            backend = Backend(root, image, delegates)
            registry = root / 'global-slots'
            registry.mkdir(mode=0o700)
            slots = Slots(registry, SlotPolicy('fixture-only', ('ecc-fixture',), 1, 2))
            slots.initialize()
            if slots.claim(lease) != 'granted':
                raise SlotError('réservation du run de recette refusée')
            claimed = True
            snapshot = backend.snapshot
            report['snapshot'] = asdict(snapshot)
            report['stage'] = 'prepare'
            deadline = time.monotonic() + timeout
            for phase in ('security', 'review'):
                # Literal narrowing for the protocol, no input-controlled command.
                if phase == 'security':
                    request = AuditRequest(uuid.uuid4().hex, 'security', snapshot, MODEL,
                                           ecc.SECURITY_PROMPT, ecc.ECC_SECURITY_COMMAND, deadline)
                else:
                    request = AuditRequest(uuid.uuid4().hex, 'review', snapshot, MODEL,
                                           ecc.REVIEW_PROMPT, ecc.ECC_REVIEW_COMMAND, deadline)
                backend.prepare(request)
            pair = (Attempt(lease.run_id, uuid.uuid4().hex), Attempt(lease.run_id, uuid.uuid4().hex))
            slots.request_pair(pair)
            tickets = dict(zip(('security', 'review'), pair, strict=True))
            report['stage'] = 'start'
            for handle in backend.handles.values():
                handle.start()
            report['stage'] = 'collect'
            for handle in backend.handles.values():
                receipt = handle.collect(deadline)
                if receipt is not None:
                    receipts.append(receipt)
        except Exception as exc:
            report['error_type'] = type(exc).__name__
            raise
        finally:
            cleanup = time.monotonic() + 10
            interruption: BaseException | None = None
            handles = backend.handles if backend is not None else {}
            for phase, handle in handles.items():
                try:
                    stopped = handle.stop(cleanup)
                except BaseException as exc:
                    stopped = False
                    if not isinstance(exc, Exception):
                        interruption = exc
                report['audits'][phase] = {'mount_verified': handle.mount_verified,
                                           'witness_verified': handle.witness_verified,
                                           'stopped': stopped,
                                           'host_proof': handle.host_proof,
                                           'witness_proof': handle.witness_proof,
                                           'cleanup_proof': handle.cleanup_proof}
            if slots is not None:
                # Stop ALL handles first, even if the SQLite store is unavailable.
                for phase, ticket in tickets.items():
                    if report['audits'].get(phase, {}).get('stopped') is True:
                        try:
                            slots.finish_attempt(ticket, lambda _: True)
                        except BaseException as exc:
                            report['audits'][phase]['slot_release_failed'] = True
                            if not isinstance(exc, Exception):
                                interruption = exc
                if claimed and all(item['stopped'] for item in report['audits'].values()):
                    try:
                        slots.finish_run(lease, lambda _: True)
                    except BaseException as exc:
                        report['run_slot_release_failed'] = True
                        if not isinstance(exc, Exception):
                            interruption = exc
                try:
                    report['global_slots'] = list(slots.counts())
                except BaseException as exc:
                    report['global_slots'] = None  # registry unavailable
                    if not isinstance(exc, Exception):
                        interruption = exc
            if backend is not None:
                report['receipts'] = [{'phase': receipt.evidence.phase, 'job_id': receipt.job_id,
                                       'status': receipt.evidence.status(backend.snapshot),
                                       'duration_sec': receipt.duration_sec} for receipt in receipts]
                report['smoke_passed'] = (len(receipts) == 2 and all(
                    receipt.evidence.status(backend.snapshot) == 'pass' for receipt in receipts)
                    and all(item['stopped'] for item in report['audits'].values())
                    and report.get('global_slots') == [0, 0, 0])
            (root / 'ecc-smoke.json').write_text(json.dumps(report, indent=2) + '\n')
            if interruption is not None:
                raise interruption
        return report
    finally:
        os.close(fd)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('--security-delegate', type=Path, required=True)
    parser.add_argument('--review-delegate', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=900)
    args = parser.parse_args()
    report = run_recipe(args.out, args.image, (args.security_delegate, args.review_delegate), args.timeout)
    print(json.dumps(report, indent=2))
    raise SystemExit(0 if report['smoke_passed'] else 1)


if __name__ == '__main__':
    main()
