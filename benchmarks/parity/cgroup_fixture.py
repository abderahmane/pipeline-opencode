"""Dedicated cgroup v2 for the offline V1 diagnostic, never a production delegate.

The host operator provisions a fresh, bounded subtree. No chown, mount, daemon
configuration or host-side kill is performed by this module.
"""
from __future__ import annotations

import os
import re
import select
import subprocess
import sys
from pathlib import Path

from opencode_pipeline import cgroups

ROOT = Path('/sys/fs/cgroup')
UID = 1000
_LIMITS = {'memory.max': 4 * 1024**3, 'memory.swap.max': 0, 'pids.max': 512}
_CONTROLLERS = {'cpu', 'memory', 'pids'}
_PARENT = re.compile(r'(?:opencode-bench-[0-9a-f]{32}|opencodebench[0-9a-f]{32}\.slice)\Z')


def parent_identity(path: Path) -> tuple[str, str]:
    if path.parent != ROOT or not _PARENT.fullmatch(path.name) or path.resolve() != path:
        raise ValueError('fresh dedicated direct cgroup child required; never mount host root')
    return ('systemd' if path.name.endswith('.slice') else 'cgroupfs', '/' + path.name)


def mount_root(text: str, point: Path) -> str:
    """Require a writable real cgroup2 mount, not a lookalike directory."""
    matches = []
    for line in text.splitlines():
        before, sep, after = line.partition(' - ')
        left, right = before.split(), after.split()
        if sep and len(left) >= 6 and len(right) >= 3 and left[4] == str(point):
            if right[0] != 'cgroup2' or 'rw' not in left[5].split(',') or 'rw' not in right[2].split(','):
                raise ValueError('writable cgroup v2 mount required')
            matches.append(left[3])
    if len(matches) != 1:
        raise ValueError('unambiguous cgroup v2 mount required')
    return matches[0]


def _text(root: Path, name: str) -> str:
    return (root / name).read_text(encoding='ascii').strip()


def _protected(root: Path, name: str) -> str:
    path = root / name
    st = path.stat()
    if st.st_uid != 0 or st.st_mode & 0o022 or path.is_symlink():
        raise ValueError(f'root-owned immutable-to-operator limit required: {name}')
    return _text(root, name)


def validate_limits(root: Path) -> None:
    # Commands leave Docker's original scope when attached. Bound the enclosing
    # subtree itself, not just the Docker scope. The diagnostic UID cannot edit
    # these limits. Require the controllers on the children too.
    for name, maximum in _LIMITS.items():
        value = _protected(root, name)
        if not value.isdecimal() or not 0 <= int(value) <= maximum or (maximum and int(value) == 0):
            raise ValueError(f'bounded delegated limit required: {name}')
    cpu = _protected(root, 'cpu.max').split()
    if (len(cpu) != 2 or not all(x.isdecimal() for x in cpu)
            or not 0 < int(cpu[0]) <= 2 * int(cpu[1]) or int(cpu[1]) <= 0):
        raise ValueError('delegated cpu.max must be at most two CPUs')
    if not _CONTROLLERS <= set(_text(root, 'cgroup.subtree_control').split()):
        raise ValueError('cpu, memory and pids controllers required in delegated subtree')


def validate_empty(root: Path) -> None:
    if ('populated 0' not in _text(root, 'cgroup.events').splitlines()
            or _text(root, 'cgroup.procs') or any(p.is_dir() for p in root.iterdir())):
        raise ValueError('delegated subtree not empty; stop and inspect, do not kill unrelated processes')


def validate_host(root: Path) -> tuple[str, str]:
    driver, expected = parent_identity(root)
    if mount_root(Path('/proc/self/mountinfo').read_text(), ROOT) != '/':
        raise ValueError('host cgroup namespace and full host view required for operator checks')
    # No nested bind pretending to be the dedicated parent.
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        fields = line.split()
        if len(fields) >= 5 and (fields[4] == str(root) or fields[4].startswith(str(root) + '/')):
            raise ValueError('nested mount in delegated subtree refused')
    owned, _ = cgroups.possession_montage(root, UID)
    if not owned or not (root / 'cgroup.kill').is_file():
        raise ValueError('dedicated UID 1000 delegation and kernel cgroup.kill required')
    validate_limits(root)
    validate_empty(root)
    return driver, expected


def verify_residence(expected: str, actual: str) -> None:
    if not actual.startswith(expected + '/') or any(p in ('.', '..', '') for p in actual[1:].split('/')):
        raise ValueError('container does not reside inside its dedicated cgroup parent')


def probe_inside(expected: str) -> dict[str, object]:
    """Run before the agent: real kernel placement, attach, setsid and cleanup."""
    if not expected.startswith('/') or not _PARENT.fullmatch(expected[1:]):
        raise ValueError('invalid expected cgroup path')
    if os.geteuid() != UID or mount_root(Path('/proc/self/mountinfo').read_text(), ROOT) != expected:
        raise ValueError('dedicated mounted subtree or UID mismatch')
    residence = cgroups.cgroup_soi()
    verify_residence(expected, residence)
    owned, _ = cgroups.possession_montage(ROOT, UID)
    if not owned or not cgroups.required() or not cgroups.enabled() or cgroups.configured_root() != ROOT:
        raise ValueError('mandatory cgroup controls not established')
    validate_limits(ROOT)
    ready, _ = cgroups.readiness()
    if not ready:
        raise ValueError('production cgroup readiness refused real attach')
    group = cgroups.create_run_cgroup()
    if group is None:
        raise ValueError('independent attach group unavailable')
    # The child waits on stdin before doing anything. Only after confirmed
    # placement does it create a new session. Never use host PIDs for cleanup.
    child: subprocess.Popen[str] | None = None
    attached = False
    try:
        child = subprocess.Popen([sys.executable, '-c',
                                  'import sys,os,time; sys.stdin.read(1); os.setsid(); '
                                  'print(os.getpid(), flush=True); time.sleep(30)'],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
        if not group.attach(child.pid):
            raise ValueError('independent cgroup attach refused')
        attached = True
        expected_child = expected + '/' + group.path.name
        if cgroups.cgroup_soi(Path(f'/proc/{child.pid}/cgroup').read_text()) != expected_child:
            raise ValueError('kernel did not confirm attached child residence')
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write('1')
        child.stdin.flush()
        # Bounded pipe wait; child prints only after changing session.
        if not select.select([child.stdout], [], [], 5)[0] or child.stdout.readline().strip() != str(child.pid):
            raise ValueError('setsid witness absent')
        if (os.getsid(child.pid) != child.pid
                or cgroups.cgroup_soi(Path(f'/proc/{child.pid}/cgroup').read_text()) != expected_child):
            raise ValueError('session escape containment not confirmed')
        (group.path / 'cgroup.kill').write_text('1\n', encoding='ascii')
        if child.wait(timeout=5) != -9:
            raise ValueError('cgroup.kill did not kill witness')
        validate_empty(group.path)
    finally:
        try:
            if child is not None:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                for stream in (child.stdin, child.stdout):
                    if stream is not None:
                        stream.close()
        finally:
            group.kill_and_clean()
    if not attached or group.path.exists():
        raise ValueError('cgroup witness cleanup not confirmed')
    return {'schema': 'bench-cgroup-probe/v1', 'residence': residence,
            'production_readiness': True, 'kernel_attach': True, 'setsid_contained': True,
            'kernel_kill': True, 'witness_removed': True, 'campaign_admissible': False}
