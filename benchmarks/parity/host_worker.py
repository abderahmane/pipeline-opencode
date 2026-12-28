"""Synthetic-only host lifecycle recipe for V2-L13. No GitLab or AI network.

Requires two dedicated, empty, bounded cgroup v2 parents on a disposable VM.
A fixed trusted Python witness waits on a pipe before changing its session.
This is not a transport for arbitrary pipeline or agent commands.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import select
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from benchmarks.parity import cgroup_fixture, sandbox
from benchmarks.parity.ecc_docker import empty_group, inode, remaining, wait_empty
from opencode_pipeline import admission, statuses
from opencode_pipeline.host_slots import AttemptBoundary, T, current
from opencode_pipeline.multi_repo import Coordinator, Worker
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)
from opencode_pipeline.v2_host_controller import HostController

_REPOS = ('fixture-backend', 'fixture-frontend')
_TRACKER = 'fixture-only'
_WITNESS = (
    'import os,sys,time; '
    'assert sys.stdin.read(1)=="1"; os.setsid(); '
    'print(os.getpid(),flush=True); time.sleep(60)'
)


class Boundary:
    """Trusted host fixture, not an arbitrary-command execution adapter."""

    def __init__(self, parent: Path, attempt: Attempt) -> None:
        self.parent = parent
        self.parent_id = inode(parent)
        self.group = parent / ('fixture-' + attempt.attempt_id)
        self.group_id: tuple[int, int] | None = None
        self.child: subprocess.Popen[str] | None = None
        self.proof = False
        self.created = False

    def _pinned(self) -> None:
        if (self.parent.resolve() != self.parent or inode(self.parent) != self.parent_id
                or self.group.resolve() != self.group or self.group_id != inode(self.group)):
            raise SlotError('cgroup substitué')

    def invoke(self, call: Callable[[], T], deadline: float) -> T:
        remaining(deadline)
        return call()

    def launch(self, timeout: float) -> int:
        deadline = time.monotonic() + timeout
        cgroup_fixture.validate_host(self.parent)
        if inode(self.parent) != self.parent_id:
            raise SlotError('parent substitué')
        self.group.mkdir()
        self.created = True
        self.group_id = inode(self.group)
        self._pinned()
        self.child = subprocess.Popen([sys.executable, '-I', '-S', '-c', _WITNESS],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, text=True,
                                      env={'PATH': '/usr/bin:/bin', 'LANG': 'C'}, cwd='/')
        child = self.child
        if child.stdin is None or child.stdout is None:
            raise SlotError('témoin sans canal')
        (self.group / 'cgroup.procs').write_text(str(child.pid) + '\n', encoding='ascii')
        expected = '0::/' + self.parent.name + '/' + self.group.name
        residence = Path(f'/proc/{child.pid}/cgroup')
        if residence.read_text().strip() != expected:
            raise SlotError('placement non confirmé')
        child.stdin.write('1')
        child.stdin.flush()
        child.stdin.close()
        if not select.select([child.stdout], [], [], remaining(deadline))[0]:
            raise SlotError('témoin hors délai')
        if (child.stdout.readline().strip() != str(child.pid) or os.getsid(child.pid) != child.pid
                or residence.read_text().strip() != expected):
            raise SlotError('session témoin non confinée')
        self.proof = True
        return 0

    def stop(self, deadline: float) -> bool:
        if not self.created:
            return self.child is None
        try:
            self._pinned()
            (self.group / 'cgroup.kill').write_text('1\n', encoding='ascii')
            # If attach failed, this fixed trusted witness may still be waiting
            # outside the group. Kill the exact Popen child, never a supplied PID.
            if self.child is not None:
                if not self.proof and self.child.poll() is None:
                    self.child.kill()
                self.child.wait(timeout=remaining(deadline))
                if self.proof and self.child.returncode != -9:
                    return False
            wait_empty(self.group, deadline)
            self._pinned()
            self.group.rmdir()
            self.created = False
            return True
        except (OSError, ValueError, SlotError, subprocess.SubprocessError):
            return False
        finally:
            if self.child is not None:
                for stream in (self.child.stdin, self.child.stdout):
                    if stream is not None:
                        stream.close()


class FixtureWorker:
    def __init__(self, parent: Path) -> None:
        cgroup_fixture.validate_host(parent)
        self.parent = parent
        self.parent_id = inode(parent)
        self.boundaries: list[Boundary] = []

    def prepare_attempt(self, attempt: Attempt) -> AttemptBoundary:
        boundary = Boundary(self.parent, attempt)
        self.boundaries.append(boundary)
        return boundary

    def run(self, deadline: float) -> int:
        gate = current()
        if gate is None:
            raise SlotError('contrôleur hôte absent')
        # The boundary owns the fixed witness; two distinct grants per worker.
        for _ in range(2):
            def launch(timeout: float) -> int:
                return self.boundaries[-1].launch(timeout)
            gate.run(launch, remaining(deadline))
        return 0

    def stop(self, deadline: float) -> bool:
        outcomes = [item.stop(deadline) if item.created else True for item in self.boundaries]
        return (all(outcomes) and inode(self.parent) == self.parent_id
                and empty_group(self.parent) and not any(p.is_dir() for p in self.parent.iterdir()))


class FixtureBackend:
    def prepare(self, worker: Worker, lease: Lease) -> FixtureWorker:
        if worker.repo != lease.repo or worker.repo not in _REPOS:
            raise SlotError('worker synthétique requis')
        return FixtureWorker(cgroup_fixture.ROOT / worker.cgroup.lstrip('/'))


class Reader:
    """Read-only in-memory fixture, explicitly not GitLab."""

    def current_username(self) -> str:
        return 'fixture-runner'

    def get_issue(self, project: str, iid: int) -> dict | None:
        if project != _TRACKER or iid not in (1, 2):
            return None
        return {'iid': iid, 'state': 'opened', 'labels': [f'repo::{_REPOS[iid-1]}', statuses.TODO],
                'author': {'username': 'fixture-author', 'state': 'active'}}

    def list_label_events(self, project: str, iid: int) -> list[dict]:
        return []

    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        return []

    def search_pa_issues(self, project: str, stable_id: str) -> list[dict]:
        return []

    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]:
        return []

    def list_issue_notes(self, project: str, iid: int) -> list[dict]:
        return []

    def post_note(self, project: str, iid: int, body: str) -> None:
        raise SlotError('écriture distante interdite')


def run_fixture(root: Path, delegates: tuple[Path, Path], timeout: int = 30) -> dict[str, object]:
    if os.geteuid() != 0:
        raise ValueError('recette opérateur dédiée uniquement')
    # Cooperating ECC recipe uses the same host lock. Dedicated parents must
    # not be shared with ANY other process/recipe, including external tools.
    fd = os.open('/run/lock/opencode-ecc-recipe.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError('verrou hôte privé requis')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _run_fixture(root, delegates, timeout)
    finally:
        os.close(fd)


def _run_fixture(root: Path, delegates: tuple[Path, Path], timeout: int) -> dict[str, object]:
    if (os.geteuid() != 0 or not 1 <= timeout <= 120 or root.resolve() != root
            or delegates[0] == delegates[1]):
        raise ValueError('recette synthétique sur VM dédiée uniquement')
    sandbox._separate(root, Path(__file__).resolve().parents[2], *delegates)
    for delegate in delegates:
        cgroup_fixture.validate_host(delegate)
    if inode(delegates[0]) == inode(delegates[1]):
        raise ValueError('parents cgroup distincts requis')
    root.mkdir(mode=0o700, exist_ok=False)
    registry = root / 'registry'
    registry.mkdir(mode=0o700)
    slots = Slots(registry, SlotPolicy(_TRACKER, _REPOS, 2, 1))
    slots.initialize()
    workers = []
    for index, (repo, parent) in enumerate(zip(_REPOS, delegates, strict=True)):
        data, state, cache = (root / f'{index}-{kind}' for kind in ('data', 'state', 'cache'))
        for path in (data, state, cache):
            path.mkdir(mode=0o700)
        workers.append(Worker(repo, data, state, cache, f'fixture-agent-{index}', f'fixture-net-{index}', '/' + parent.name))
    context = admission.AdmissionContext(Reader(), _TRACKER, ('fixture-author',), ('fixture-author',),
                                         supported_repos=frozenset(_REPOS))
    controller = HostController(Coordinator(slots, workers, context), FixtureBackend())
    deadline = time.monotonic() + timeout
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(controller.run, Lease(f'fixture-{i}', repo, i), deadline)
                   for i, repo in enumerate(_REPOS, 1)]
        results = [future.result(timeout=timeout + 15) for future in futures]
    counts = slots.counts()
    return {'schema': 'v2-l13-host-fixture/v1', 'synthetic': True, 'results': results,
            'remaining_slots': list(counts), 'fixture_passed': results == [0, 0] and counts == (0, 0, 0),
            'production_ready': False, 'decision': 'no-go'}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--delegate-a', type=Path, required=True)
    parser.add_argument('--delegate-b', type=Path, required=True)
    args = parser.parse_args()
    try:
        report = run_fixture(args.out, (args.delegate_a, args.delegate_b))
    except (OSError, ValueError, SlotError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'recette refusée : {type(exc).__name__}\n')
    print(json.dumps(report, indent=2))
    if report['fixture_passed'] is not True:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
