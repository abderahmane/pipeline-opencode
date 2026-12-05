"""Offline contract tests; synthetic mountinfo/cgroup files are NOT kernel proof."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from benchmarks.parity import ecc_docker as backend
from benchmarks.parity.ecc_docker_entry import require_write_refusal
from opencode_pipeline import ecc
from opencode_pipeline.ecc_parallel_supervisor import AuditRequest

IMAGE = 'sha256:' + 'a' * 64
NAME = 'bench-ecc-' + 'b' * 32
PARENT = '/opencode-bench-' + 'c' * 32
MOUNTS = '\n'.join([
    '1 0 0:1 / / ro - overlay overlay rw',
    '2 1 0:2 /fixture /audit-repo ro - ext4 /dev/x rw',
    '3 1 0:3 /code /audit-code ro - ext4 /dev/x rw',
    f'4 1 0:4 {PARENT} /sys/fs/cgroup rw - cgroup2 cgroup rw',
    '5 1 0:5 / /tmp rw - tmpfs tmpfs rw',
])


def test_mountinfo_exact_readonly_and_delegation():
    backend.verify_mounts(MOUNTS, PARENT)


@pytest.mark.parametrize('change', [
    lambda s: s.replace('/audit-repo ro', '/audit-repo rw'),
    lambda s: s.replace('/audit-code ro', '/audit-code rw'),
    lambda s: s.replace('/ / ro', '/ / rw'),
    lambda s: s.replace(PARENT, '/'),
    lambda s: s.replace('cgroup2 cgroup', 'tmpfs tmpfs'),
    lambda s: s.replace('/sys/fs/cgroup rw', '/sys/fs/cgroup ro'),
    lambda s: s + '\n6 2 0:6 / /audit-repo/.git rw - tmpfs tmpfs rw',
    lambda s: s + '\n6 2 0:6 / /audit-repo/.git ro - tmpfs tmpfs rw',
    lambda s: s + '\n6 1 0:6 / /unreviewed rw - ext4 /dev/x rw',
    lambda s: s + '\n6 1 0:6 / /audit-repo ro - tmpfs tmpfs rw',
])
def test_mountinfo_rejects_missing_or_ambiguous_barrier(change):
    with pytest.raises(ValueError):
        backend.verify_mounts(change(MOUNTS), PARENT)


def test_real_host_mountinfo_is_not_a_worker():
    # Actual local /proc, not a fixture. Never claim a positive sandbox proof.
    with pytest.raises(ValueError):
        backend.verify_mounts(Path('/proc/self/mountinfo').read_text(), PARENT)


def info_for(repo, code, delegate):
    return {'Image': IMAGE, 'Config': {'User': '1000:1000'},
            'HostConfig': {'Privileged': False, 'NetworkMode': 'none', 'PidMode': '',
                           'IpcMode': 'private', 'CgroupnsMode': 'host', 'CgroupParent': PARENT,
                           'ReadonlyRootfs': True, 'CapDrop': ['ALL'],
                           'SecurityOpt': ['no-new-privileges:true'], 'RestartPolicy': {'Name': 'no'}},
            'State': {'Running': True, 'Pid': 12345},
            'Mounts': [{'Type': 'bind', 'Destination': target, 'Source': str(path), 'RW': rw}
                       for target, path, rw in [('/audit-repo', repo, False), ('/audit-code', code, False),
                                                ('/sys/fs/cgroup', delegate, True)]]}


def test_inspect_contract(tmp_path):
    repo, code, delegate = (tmp_path / name for name in ('repo', 'code', 'delegate'))
    info = info_for(repo, code, delegate)
    assert backend.verify_container(info, IMAGE, PARENT, repo, code, delegate) == 12345
    variants = []
    for key, val in [('Privileged', True), ('NetworkMode', 'host'), ('PidMode', 'host'),
                     ('CgroupParent', '/'), ('ReadonlyRootfs', False), ('CapDrop', []),
                     ('SecurityOpt', []), ('CapAdd', ['SYS_ADMIN']), ('IpcMode', 'host')]:
        modified = copy.deepcopy(info)
        modified['HostConfig'][key] = val
        variants.append(modified)
    wrong = copy.deepcopy(info)
    wrong['Mounts'][0]['RW'] = True
    variants.append(wrong)
    extra = copy.deepcopy(info)
    extra['Mounts'].append({'Type': 'bind', 'Source': '/var/run/docker.sock', 'Destination': '/socket', 'RW': True})
    variants.append(extra)
    for variant in variants:
        with pytest.raises(ValueError):
            backend.verify_container(variant, IMAGE, PARENT, repo, code, delegate)


def test_command_never_forwards_host_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic-canary-not-forwarded')
    monkeypatch.setenv('DOCKER_HOST', 'tcp://untrusted.example.invalid:2375')
    paths = [tmp_path / n for n in ('repo', 'code', 'delegate')]
    args = backend.command(IMAGE, NAME, *paths, PARENT)
    assert '--network=none' in args and '--read-only' in args and '--cap-drop=ALL' in args
    assert '--pull=never' in args and '--privileged' not in args
    assert all('synthetic-canary' not in arg and 'untrusted.example' not in arg for arg in args)
    assert sum(',readonly' in arg for arg in args) == 2
    assert 'PIPELINE_CGROUP_REQUIRED=true' in args and 'ECC_PARALLEL_AUDITS=false' in args
    with pytest.raises(ValueError):
        backend.command('latest', NAME, *paths, PARENT)


def test_synthetic_repo_and_fingerprint(tmp_path):
    source, snapshot = backend.synthetic_source(tmp_path)
    assert len(snapshot.tree) == len(snapshot.head) == 40
    before = backend.fingerprint(source)
    (source / 'result.txt').write_text('changed')
    assert backend.fingerprint(source) != before
    (source / 'alias').symlink_to('result.txt')
    with pytest.raises(ValueError):
        backend.fingerprint(source)


def test_fingerprint_rejects_hardlink(tmp_path):
    (tmp_path / 'a').write_text('x')
    os.link(tmp_path / 'a', tmp_path / 'b')
    with pytest.raises(ValueError):
        backend.fingerprint(tmp_path)


def test_recursive_populated_not_just_direct_members(tmp_path):
    (tmp_path / 'cgroup.procs').write_text('')
    (tmp_path / 'cgroup.events').write_text('populated 1\nfrozen 0\n')
    assert not backend.empty_group(tmp_path)
    with pytest.raises(TimeoutError):
        backend.wait_empty(tmp_path, time.monotonic() + 0.01)
    (tmp_path / 'cgroup.events').write_text('populated 0\nfrozen 0\n')
    assert backend.empty_group(tmp_path)


def test_witness_requires_group_and_session(tmp_path, monkeypatch):
    group = tmp_path / 'opencode-pipeline.1.2'
    group.mkdir()
    (group / 'cgroup.procs').write_text('12345\n')
    (group / 'cgroup.kill').write_text('')
    proc = tmp_path / 'proc/12345'
    proc.mkdir(parents=True)
    (proc / 'cgroup').write_text(f'0::{PARENT}/{group.name}\n')
    monkeypatch.setattr(backend, 'PROC', proc.parent)
    monkeypatch.setattr(backend.os, 'getsid', lambda pid: 42)
    with pytest.raises(ValueError, match='detached witness'):
        backend.kill_witness(tmp_path, PARENT, group.name, time.monotonic() + 1, 9876)
    assert (group / 'cgroup.kill').read_text() == ''
    with pytest.raises(ValueError, match='group name'):
        backend.kill_witness(tmp_path, PARENT, '../outside', time.monotonic() + 1, 9876)


class FakeDocker:
    """A subprocess for the wire protocol, simulated Docker and kernel proof."""
    def __init__(self, repo, code, delegate, *, bad_mount=False, bad_receipt=False):
        self.repo, self.code, self.delegate = repo, code, delegate
        self.bad_mount, self.bad_receipt = bad_mount, bad_receipt
        self.calls = []
        self.present = False
        self.identifier = 'd' * 64

    def invoke(self, args, deadline):
        self.calls.append(args)
        if args[0] == 'create':
            self.present = True
            return self.identifier
        if args[0] == 'inspect':
            info = info_for(self.repo, self.code, self.delegate)
            info['Id'] = self.identifier
            if self.bad_mount:
                info['Mounts'][0]['RW'] = True
            return json.dumps([info])
        if args[:2] == ['container', 'ls']:
            return self.identifier if self.present else ''
        if args[0] == 'rm':
            self.present = False
            return self.identifier
        raise AssertionError(args)

    def attach(self, name):
        program = ('import sys,json; assert sys.stdin.readline()=="PROBE\\n"; '
                   'print(json.dumps({"witness_group":"opencode-pipeline.1.2"}),flush=True); '
                   'r=json.loads(sys.stdin.readline()); '
                   'print(json.dumps({"job_id":r["job_id"],"model":r["model"],'
                   '"exit_code":0,"duration_sec":0.0,"output":"VERDICT: PASS"'
                   + (',"readonly_verified":True' if self.bad_receipt else '') + '}),flush=True)')
        return subprocess.Popen([sys.executable, '-c', program], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


@pytest.fixture
def handle(tmp_path, monkeypatch):
    repo, code, delegate = (tmp_path / name for name in ('repo', 'code', 'delegate'))
    for path in (repo, code, delegate):
        path.mkdir()
    (repo / 'test').write_text('snapshot')
    (delegate / 'cgroup.kill').write_text('')
    (delegate / 'cgroup.events').write_text('populated 0\n')
    (delegate / 'cgroup.procs').write_text('')
    docker = FakeDocker(repo, code, delegate)
    request = AuditRequest('a' * 32, 'security', ecc._Snapshot('tree', 'head', 'main'), backend.MODEL,
                           ecc.SECURITY_PROMPT, None, time.monotonic() + 10)
    value = backend.Handle(docker, IMAGE, request, repo, code, delegate, PARENT, PARENT)
    # These are explicitly synthetic host observations, NOT a real Docker pass.
    monkeypatch.setattr(value, '_pinned', lambda: None)
    monkeypatch.setattr(backend.cgroup_fixture, 'validate_host', lambda root: ('cgroupfs', PARENT))
    monkeypatch.setattr(backend, 'verify_pid', lambda *args: {'host_fixture': True})
    monkeypatch.setattr(backend, 'verify_image_code', lambda *args: {'fixture': 'digest'})
    monkeypatch.setattr(backend, 'kill_witness', lambda *args: {'witness_fixture': True})
    proc = tmp_path / 'proc/12345/fd'
    proc.mkdir(parents=True)
    monkeypatch.setattr(backend, 'PROC', tmp_path / 'proc')
    # Works when pytest runs as non-root too: use actual file owner as test fixture.
    real_stat = Path.stat

    def fixture_stat(path, *args, **kwargs):
        if path == proc:
            return type('Stat', (), {'st_uid': 0})()
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', fixture_stat)
    return value, docker


def test_wire_candidate_and_host_cleanup(handle):
    value, docker = handle
    value.start()
    result = value.collect(time.monotonic() + 5)
    assert result is not None and result.evidence.status(value.request.snapshot) == 'pass'
    assert value.cleanup_proof['recursive_populated'] == 0
    assert not docker.present and value.stop(time.monotonic() + 1)


def test_bad_mount_never_releases_worker(handle):
    value, docker = handle
    docker.bad_mount = True
    with pytest.raises(ValueError):
        value.start()
    assert not value.mount_verified and not value.witness_verified
    assert value.stop(time.monotonic() + 3)
    assert not docker.present


def test_receipt_cannot_supply_proof(handle):
    value, docker = handle
    docker.bad_receipt = True
    value.start()
    assert value.collect(time.monotonic() + 3) is None
    assert value.stop(time.monotonic() + 3)


def test_changed_snapshot_invalidates_receipt(handle):
    value, _ = handle
    value.start()
    (value.repo / 'test').write_text('changed')
    result = value.collect(time.monotonic() + 3)
    assert result is not None and result.evidence.status(value.request.snapshot) == 'incertain'


def test_cleanup_does_not_accept_populated_subtree(handle):
    value, _ = handle
    value.start()
    (value.delegate / 'cgroup.events').write_text('populated 1\n')
    assert not value.stop(time.monotonic() + 0.02)
    assert not value.stopped


def test_prepare_only_never_kills(handle):
    value, docker = handle
    assert value.stop(time.monotonic() + 1)
    assert not docker.calls and (value.delegate / 'cgroup.kill').read_text() == ''


def test_write_probe_actually_refuses_writable_fixture(tmp_path):
    with pytest.raises(ValueError, match='unexpectedly writable'):
        require_write_refusal(tmp_path)
    assert (tmp_path / '.ecc-write-probe').exists()


def test_write_probe_rejects_permission_error_not_ro(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError('denied')
    monkeypatch.setattr(os, 'open', denied)
    with pytest.raises(ValueError, match='not EROFS'):
        require_write_refusal(tmp_path)


def test_docker_cli_reads_bounded_output_without_docker(monkeypatch):
    fake = object.__new__(backend.Docker)
    fake.prefix = [sys.executable, '-c', 'print("x"*10000)']
    fake.env = {'PATH': os.defpath}
    monkeypatch.setattr(backend, 'MAX_WIRE', 1024)
    with pytest.raises(ValueError, match='too large'):
        fake.invoke(['test'], time.monotonic() + 2)


def test_docker_cli_has_absolute_deadline():
    fake = object.__new__(backend.Docker)
    fake.prefix = [sys.executable, '-c', 'import time; time.sleep(30)']
    fake.env = {'PATH': os.defpath}
    with pytest.raises(TimeoutError):
        fake.invoke(['test'], time.monotonic() + 0.05)


def test_unknown_creation_result_not_cleanup_proof(handle):
    value, docker = handle
    value.started = True
    docker.present = True
    assert not value.stop(time.monotonic() + 2)
    assert not docker.present and not value.cleanup_proof


def test_faked_positive_without_parent_witness_refused(handle):
    value, _ = handle
    value.start()
    value.witness_verified = False
    assert value.collect(time.monotonic() + 2) is None
    assert value.stop(time.monotonic() + 2)


def test_image_code_mismatch_refused(tmp_path, monkeypatch):
    remote = tmp_path / '123/root/app/opencode_pipeline'
    remote.mkdir(parents=True)
    (remote / 'ecc.py').write_text('different source')
    monkeypatch.setattr(backend, 'PROC', tmp_path)
    with pytest.raises(ValueError, match='does not match'):
        backend.verify_image_code(123)


def test_two_delegates_must_be_distinct(tmp_path):
    delegate = tmp_path / 'delegate'
    delegate.mkdir()
    with pytest.raises(ValueError, match='two distinct'):
        backend.Backend(tmp_path, IMAGE, (delegate, delegate))


def test_real_local_cgroup_mount_is_refused_if_readonly():
    text = Path('/proc/self/mountinfo').read_text()
    # Portable to a qualified Linux CI host: only assert this negative when
    # the kernel actually exposes the read-only condition.
    lines = [line for line in text.splitlines() if line.split()[4] == '/sys/fs/cgroup']
    if not lines or 'ro' not in lines[0].split()[5].split(','):
        pytest.skip('local kernel does not expose read-only cgroup mount')
    with pytest.raises(ValueError, match='writable cgroup v2 mount required'):
        backend.cgroup_fixture.mount_root(text, backend.ROOT)
