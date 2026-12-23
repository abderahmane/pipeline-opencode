"""Isolated test execution; offline pre-approved test profiles only."""
from __future__ import annotations

import hashlib
import io
import json
import re
import subprocess
import tarfile
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

from .git_ops import CmdResult
from .v2_docker import Docker, WorkVolume
from .v2_new_files import without_new_tests
from .v2_output_guard import manifest, validate_archive
from .v2_run_state import STATES, RunJournal
from .v2_staging import scan_archive
from .v2_test_profiles import LAUNCHER, PROFILES, plan
from .v2_worktree_guard import pack_tree

PYTHON_TEST = "import sys,unittest; sys.path[:0]=['/work','/deps']; suite=unittest.defaultTestLoader.discover('/work/tests'); sys.exit(125 if not suite.countTestCases() else int(not unittest.TextTestRunner().run(suite).wasSuccessful()))"
# Verify discovery of at least one test case in each newly admitted unittest file.
# Test implementations remain untrusted; this is discovery evidence, not a review.
PYTHON_TEST_NEW = r"""import json,sys,unittest
from pathlib import Path
sys.path[:0]=['/work','/deps']
suite=unittest.defaultTestLoader.discover('/work/tests')
def cases(node):
 if isinstance(node,unittest.TestSuite):
  for child in node: yield from cases(child)
 else: yield node
found=set()
for case in cases(suite):
 module=sys.modules.get(case.__class__.__module__)
 name=getattr(module,'__file__',None)
 if name: found.add(str(Path(name).resolve()))
if not set(json.loads(sys.argv[1])) <= found or not suite.countTestCases(): sys.exit(125)
sys.exit(int(not unittest.TextTestRunner().run(suite).wasSuccessful()))
"""
MAX_TEST_TIMEOUT = setting('v2_test_sandbox.max_test_timeout', 300)
MAX_LOG = setting('v2_test_sandbox.max_log', 256 * 1024)
TEST_CODE = "from pathlib import Path; import sys; sys.exit(0 if Path('/work/canary.txt').read_text() == 'green' else 1)"


def scan_output(raw: bytes, scanner: Path, scanner_sha: str, *, forbidden: tuple[bytes, ...] = ()) -> None:
    if any(marker and marker in raw for marker in forbidden):
        raise ValueError('forbidden-output-content')
    if not raw:
        return
    if len(raw) > 8 * 1024**2:
        raise ValueError('output-limit')
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:', format=tarfile.USTAR_FORMAT) as tar:
        info = tarfile.TarInfo('output.txt')
        info.size = len(raw)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(raw))
    if scan_archive(buf.getvalue(), scanner, scanner_sha)['status'] != 'PASS':
        raise ValueError('output-secret-scan')


def failed(journal: RunJournal) -> None:
    if 'FAILED_RETAINED' in STATES[journal.row['state']]:
        journal.transition('FAILED_RETAINED')


def jest_required_tests(output: str, paths: tuple[str, ...]) -> bool:
    """A successful Jest suite must explicitly include every required new file.

    Do not equate a missing/skipped suite with green. Other npm runners retain
    their existing profile behavior; this is specifically Jest evidence.
    """
    clean = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output)
    if not re.search(r'(?im)^Test Suites:|^> jest(?:\s|$)',clean):
        return True  # non-Jest profile; no Jest claim
    passed = set()
    for line in clean.splitlines():
        m = re.match(r'^\s*PASS\s+(\S+)(?:\s|$)',line)
        if m:
            name=m.group(1)
            if name.startswith('/work/'):
                name=name[6:]
            elif name.startswith('./'):
                name=name[2:]
            passed.add(name)
    return set(paths) <= passed


def valid_test_timeout(timeout: object) -> bool:
    """Bound every independent test run, including resume and TDD."""
    return type(timeout) is int and 0 < timeout <= MAX_TEST_TIMEOUT


def run_tests_v2(repo_dir: Path, repo_type: str | None, timeout: int, *, docker: Docker,
                 images: dict[str, Any], seccomp: Path, scanner: Path, scanner_sha: str,
                 journal: RunJournal, dependencies: WorkVolume | None = None,
                 probe_only: bool = False, planned_new: tuple[str, ...] = (),
                 omit_new_tests: tuple[str, ...] = (), required_new_tests: tuple[str, ...] = ()) -> CmdResult:
    if not valid_test_timeout(timeout):
        return CmdResult(125, '', 'invalid-test-timeout')
    if repo_type not in PROFILES | {'r10-synthetic'} or (repo_type == 'r10-synthetic' and dependencies is not None):
        return CmdResult(125, '', 'unsupported-test-profile')
    try:
        raw, before = pack_tree(repo_dir, exclude_generated=True)
        if planned_new and not probe_only:
            raise ValueError('planned-files-probe-only')
        if omit_new_tests:
            raw = without_new_tests(raw, omit_new_tests)
        if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
            raise ValueError('test-staging-scan')
        commands = () if repo_type in ('r10-synthetic', 'python-unittest') else plan(repo_type, set(manifest(validate_archive(raw))) | set(planned_new))
        if probe_only and not commands:
            raise ValueError('unsupported-test-probe')
        argv = (['-I', '-c', TEST_CODE if repo_type == 'r10-synthetic' else PYTHON_TEST]
                if not commands else ['-I', '-c', LAUNCHER, json.dumps(commands),
                                      'probe' if probe_only else 'test', repo_type])
        if required_new_tests and repo_type == 'python-unittest':
            argv = ['-I', '-c', PYTHON_TEST_NEW, json.dumps(['/work/' + p for p in required_new_tests])]
        volume = WorkVolume(docker, journal, images['helper']['image_id'], seccomp, raw)
        journal.transition('RUNNING')
        code, output = volume.run('test', images['test']['image_id'], 'test', 'none', 'python3',
                                  argv,
                                  timeout=timeout, limit=MAX_LOG, merge_stderr=True,
                                  dependencies=dependencies, truncate=True)
        journal.transition('EXITED')
        _, after = pack_tree(repo_dir, exclude_generated=True)
        if before != after:
            raise ValueError('TEST_SIDE_EFFECT')
        scan_output(output, scanner, scanner_sha)
        journal.transition('EXPORTING')
        # No test artifact is applied. Verify/discard the isolated test volume.
        exported = volume.export()
        if scan_archive(exported, scanner, scanner_sha)['status'] != 'PASS':
            raise ValueError('test-artifact-scan')
        journal.transition('VERIFIED', evidence_sha256=hashlib.sha256(exported).hexdigest())
        volume.remove_verified()
        text = output.decode('utf-8', 'replace')
        if code == 0 and repo_type == 'node' and required_new_tests and not jest_required_tests(text, required_new_tests):
            return CmdResult(125, text, 'required-jest-test-not-observed')
        return CmdResult(code, text, '')
    except subprocess.TimeoutExpired:
        failed(journal)
        return CmdResult(124, '', 'test-timeout')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        failed(journal)
        return CmdResult(125, '', 'test-sandbox-refused')
