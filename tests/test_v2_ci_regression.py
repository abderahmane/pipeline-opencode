"""Real-process regressions for the CI-only pytest supervisor."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_procgroup import _eventually_dead

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='Linux CI supervisor')


def run_fixture(tmp_path, source, *, budget=15, grace=0.5):
    test = tmp_path / 'test_example.py'
    test.write_text(source, encoding='utf-8')
    config = tmp_path / 'pytest.ini'
    config.write_text('[pytest]\n', encoding='utf-8')
    out = tmp_path / 'report'
    xml = tmp_path / 'junit.xml'
    result = subprocess.run(
        [sys.executable, '-m', 'scripts.v2_ci_regression', '--out', str(out),
         '--timeout', str(budget), '--shutdown-grace', str(grace), '--',
         '-c', str(config), str(test), f'--junitxml={xml}'],
        cwd=ROOT, env={**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTHONWARNINGS': 'default::ResourceWarning'},
        capture_output=True, text=True, timeout=budget + 15,
    )
    assert (out / 'result.json').is_file(), result.stdout + result.stderr
    return result, json.loads((out / 'result.json').read_text()), out, xml


@pytest.mark.parametrize(('body', 'exit_code'), [('assert True', 0), ('assert False', 1)])
def test_real_pytest_exit_preserved(tmp_path, body, exit_code):
    proc, report, out, xml = run_fixture(tmp_path, f'def test_example():\n    {body}\n')
    assert proc.returncode == exit_code
    assert report['worker_exit'] == exit_code
    assert report['session_exit'] == exit_code
    assert report['reason'] == 'pytest-exited'
    assert xml.is_file()
    assert (out / 'pytest.log').is_file()
    assert 'ResourceWarning: unclosed file' not in (out / 'pytest.log').read_text()


def test_non_daemon_thread_after_summary_is_not_pass(tmp_path):
    proc, report, out, xml = run_fixture(tmp_path, '''
import threading

def test_example():
    threading.Thread(target=threading.Event().wait, daemon=False).start()
''')
    assert proc.returncode == 124
    assert report['reason'] == 'pytest-shutdown-timeout'
    assert report['session_exit'] == 0
    assert xml.is_file()
    assert '1 passed' in (out / 'pytest.log').read_text()
    assert 'Thread' in (out / 'threads.txt').read_text()


def test_escaped_child_retaining_stdout_is_detected_and_killed(tmp_path):
    pidfile = tmp_path / 'child.pid'
    proc, report, out, _ = run_fixture(tmp_path, f'''
import subprocess, sys
from pathlib import Path

def test_example():
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                             start_new_session=True)
    Path({str(pidfile)!r}).write_text(str(child.pid))
''')
    assert proc.returncode == 124
    assert report['reason'] == 'pytest-descendants-remain'
    assert report['session_exit'] == 0
    assert report['worker_exit'] == 0
    assert _eventually_dead(int(pidfile.read_text()))
    assert '1 passed' in (out / 'pytest.log').read_text()


def test_timeout_during_test_is_not_a_shutdown_timeout(tmp_path):
    proc, report, out, _ = run_fixture(tmp_path, '''
import time

def test_example():
    time.sleep(60)
''', budget=2)
    assert proc.returncode == 124
    assert report['reason'] == 'pytest-total-timeout'
    assert report['session_exit'] is None
    assert 'test_example' in (out / 'threads.txt').read_text()


def test_no_tests_collected_is_not_success(tmp_path):
    proc, report, _, _ = run_fixture(tmp_path, '# no tests\n')
    assert proc.returncode == 5
    assert report['worker_exit'] == 5
    assert report['session_exit'] == 5
