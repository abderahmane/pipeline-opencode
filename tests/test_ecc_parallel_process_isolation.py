"""Real harmless subprocesses, NOT a confinement qualification for agents."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_procgroup import _eventually_dead

_SUPERVISOR = '''
import subprocess, sys
from opencode_pipeline.procgroup import enable_subreaper, run_in_process_group
if not enable_subreaper():
    sys.exit(4)
try:
    result = run_in_process_group([sys.executable, '-c', sys.argv[1], *sys.argv[3:]],
                                  timeout=float(sys.argv[2]), kill_grace_sec=0.15)
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)
'''
_WAITING = '''
from pathlib import Path
import sys, time
ready, release = map(Path, sys.argv[1:])
ready.touch()
for _ in range(600):
    if release.exists():
        sys.exit(0)
    time.sleep(0.02)
sys.exit(9)
'''
_ESCAPE = '''
from pathlib import Path
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)'],
                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
Path(sys.argv[1]).write_text(str(child.pid))
time.sleep(12)
'''


def wait_for(path: Path, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() >= deadline:
            pytest.fail('fixture did not start')
        time.sleep(0.02)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux subreaper')
def test_distinct_supervisors_timeout_does_not_kill_peer(tmp_path):
    ready, release, escaped = (tmp_path / name for name in ('ready', 'release', 'escaped'))
    env = {**os.environ, 'PIPELINE_KILL_ESCAPED': 'true'}
    # Do not call run_in_process_group on two threads of the same supervisor.
    # These are ordinary Python fixture commands (not agents), so the existing
    # optional cgroup policy for non-agent commands applies without alteration.
    with subprocess.Popen([sys.executable, '-c', _SUPERVISOR, _WAITING, '14', str(ready), str(release)],
                          env=env, start_new_session=True) as peer:
        try:
            wait_for(ready)
            with subprocess.Popen([sys.executable, '-c', _SUPERVISOR, _ESCAPE, '2', str(escaped)],
                                  env=env, start_new_session=True) as failing:
                assert failing.wait(timeout=8) == 124
                assert escaped.exists()
                assert _eventually_dead(int(escaped.read_text()))
                assert peer.poll() is None
        finally:
            release.touch()
        assert peer.wait(timeout=5) == 0
