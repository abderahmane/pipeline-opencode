"""CI-only Linux pytest supervisor: distinguish test verdict from process exit.

Keep child stdout on a regular file (never the Actions pipe), require the real
exit status, and fail closed if a thread or descendant prevents clean shutdown.
No production runtime, test selection, or pytest exit code is overridden.
"""
from __future__ import annotations

import argparse
import atexit
import contextlib
import faulthandler
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import BinaryIO

import pytest

from opencode_pipeline.procgroup import enable_subreaper, list_processes

_STACKS: BinaryIO | None = None


class SessionWitness:
    def __init__(self, out: Path):
        self.out = out

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session, exitstatus):
        result = yield
        # After the other sessionfinish hooks (including JUnit and summary).
        # This is diagnostic only; the supervisor still requires actual exit.
        tmp = self.out / 'session.tmp'
        tmp.write_text(json.dumps({'exit': int(session.exitstatus)}), encoding='utf-8')
        tmp.replace(self.out / 'session-finished.json')
        return result


def close_stacks() -> None:
    global _STACKS
    if _STACKS is not None:
        faulthandler.unregister(signal.SIGUSR1)
        _STACKS.close()
        _STACKS = None


def worker(out: Path, args: list[str]) -> int:
    global _STACKS
    # Keep the descriptor alive through interpreter shutdown, including the
    # non-daemon thread join that happens AFTER pytest.main returns.
    _STACKS = (out / 'threads.txt').open('xb')
    atexit.register(close_stacks)
    faulthandler.register(signal.SIGUSR1, file=_STACKS, all_threads=True)
    (out / 'ready').touch(exist_ok=False)
    return int(pytest.main(args, plugins=[SessionWitness(out)]))


def descendants() -> list[dict]:
    processes = list_processes()
    owned = {os.getpid()}
    while True:
        updated = owned | {p.pid for p in processes if p.ppid in owned}
        if updated == owned:
            break
        owned = updated
    # No command line, environment, or local variables in the report.
    return [{'pid': p.pid, 'ppid': p.ppid, 'state': p.state, 'session': p.session}
            for p in processes if p.pid in owned and p.pid != os.getpid()]


def direct_children() -> list[int]:
    # Linux exposes the direct children of this single-threaded supervisor.
    # Unlike a full /proc scan, this is cheap during the entire test suite.
    pid = os.getpid()
    try:
        return [int(value) for value in Path(f'/proc/{pid}/task/{pid}/children').read_text().split()]
    except FileNotFoundError:
        # CONFIG_CHECKPOINT_RESTORE is not enabled on every Linux kernel.
        return [p.pid for p in list_processes() if p.ppid == pid]


def reap_children(exclude: int | None = None) -> list[int]:
    alive = []
    for pid in direct_children():
        if pid == exclude:
            continue
        with contextlib.suppress(ChildProcessError, ProcessLookupError):
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                alive.append(pid)
    return alive


def clear_adopted_children() -> bool:
    # Once pytest is dead, its escaped descendants are adopted by this Linux
    # subreaper. Kill only our own unreaped children, never unrelated sessions.
    deadline = time.monotonic() + 5
    while True:
        alive = reap_children()
        if not alive and not direct_children():
            return True
        if time.monotonic() >= deadline:
            return False
        for pid in alive:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.05)


def session_exit(out: Path) -> int | None:
    marker = out / 'session-finished.json'
    if not marker.exists():
        return None
    value = json.loads(marker.read_text(encoding='utf-8'))['exit']
    if type(value) is not int:
        raise ValueError('invalid pytest session status')
    return value


def diagnostic_tail(log: Path) -> None:
    # Bound the console output even if a test generated a huge parameter ID.
    with log.open('rb') as stream:
        stream.seek(max(0, log.stat().st_size - 8192))
        print(stream.read(8192).decode('utf-8', errors='replace'), flush=True)


def supervise(out: Path, args: list[str], timeout: float, shutdown_grace: float) -> int:
    if sys.platform != 'linux' or not enable_subreaper():
        raise RuntimeError('CI regression requires a Linux child subreaper')
    if direct_children():
        raise RuntimeError('CI regression supervisor requires an isolated process')
    out = out.resolve()
    out.mkdir(mode=0o700, exist_ok=False)
    log = out / 'pytest.log'
    started = time.monotonic()
    finished_at = None
    last_progress = started
    reason = 'pytest-exited'
    status = None
    snapshot = []
    cleaned = False
    canceled = False

    def cancel(signum, frame):
        nonlocal canceled
        canceled = True

    previous_term = signal.signal(signal.SIGTERM, cancel)
    previous_int = signal.signal(signal.SIGINT, cancel)
    try:
        with log.open('xb') as stream:
            proc = subprocess.Popen(
                [sys.executable, '-u', '-m', 'scripts.v2_ci_regression', '--worker', str(out), '--', *args],
                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                while True:
                    actual = proc.poll()
                    now = time.monotonic()
                    status = session_exit(out)
                    if status is not None and finished_at is None:
                        finished_at = now
                        print(f'pytest session finished: {status}; checking process exit', flush=True)
                    if canceled:
                        reason = 'pytest-canceled'
                        break
                    if actual is not None:
                        if reap_children():
                            # Give already-closing helpers a bounded grace.
                            if finished_at is None:
                                finished_at = now
                            if now - finished_at >= shutdown_grace or now - started >= timeout:
                                reason = 'pytest-descendants-remain'
                                break
                        else:
                            break
                    elif now - started >= timeout:
                        reason = 'pytest-total-timeout'
                        break
                    elif finished_at is not None and now - finished_at >= shutdown_grace:
                        reason = 'pytest-shutdown-timeout'
                        break
                    else:
                        reap_children(exclude=proc.pid)
                    if now - last_progress >= 15:
                        print(f'pytest active: {now - started:.0f}s; log bytes={log.stat().st_size}', flush=True)
                        last_progress = now
                    time.sleep(0.2)
                snapshot = descendants()
                if reason != 'pytest-exited' and proc.poll() is None and (out / 'ready').exists():
                    with contextlib.suppress(ProcessLookupError):
                        proc.send_signal(signal.SIGUSR1)
                    time.sleep(0.5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    reason = 'pytest-worker-not-reaped'
                else:
                    cleaned = clear_adopted_children()
            actual = proc.returncode
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
    if not cleaned:
        reason = 'pytest-cleanup-failed'
    elif reason == 'pytest-exited' and actual == 0 and status != 0:
        reason = 'pytest-missing-success-witness'
    if reason == 'pytest-exited':
        code = actual if actual >= 0 else 128 - actual
    elif reason == 'pytest-canceled':
        code = 130
    else:
        code = 124
    report = {'schema': 'v2-ci-regression/1', 'reason': reason, 'exit': code,
              'worker_exit': actual, 'session_exit': status, 'cleanup_complete': cleaned,
              'elapsed_seconds': round(time.monotonic() - started, 3),
              'descendants_before_cleanup': snapshot}
    (out / 'result.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    diagnostic_tail(log)
    print(json.dumps(report), flush=True)
    return code


def positive(value: str) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError('expected finite positive seconds')
    return number


def main() -> int:
    if len(sys.argv) >= 4 and sys.argv[1] == '--worker' and sys.argv[3] == '--':
        return worker(Path(sys.argv[2]), sys.argv[4:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--timeout', default=1200.0, type=positive)
    parser.add_argument('--shutdown-grace', default=45.0, type=positive)
    parser.add_argument('pytest_args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not args.pytest_args or args.pytest_args[0] != '--' or len(args.pytest_args) == 1:
        parser.error('supply pytest arguments after --')
    return supervise(args.out, args.pytest_args[1:], args.timeout, args.shutdown_grace)


if __name__ == '__main__':
    raise SystemExit(main())
