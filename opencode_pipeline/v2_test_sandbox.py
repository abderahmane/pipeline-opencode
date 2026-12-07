"""Isolated test execution; offline pre-approved Python bundles only."""
from __future__ import annotations

import hashlib
import io
import subprocess
import tarfile
from pathlib import Path
from typing import Any

from .git_ops import CmdResult
from .v2_docker import Docker, WorkVolume
from .v2_run_state import STATES, RunJournal
from .v2_staging import scan_archive
from .v2_worktree_guard import pack_tree

PYTHON_TEST = "import sys,unittest; sys.path[:0]=['/work','/deps']; suite=unittest.defaultTestLoader.discover('/work/tests'); sys.exit(125 if not suite.countTestCases() else int(not unittest.TextTestRunner().run(suite).wasSuccessful()))"
MAX_LOG = 256 * 1024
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


def run_tests_v2(repo_dir: Path, repo_type: str | None, timeout: int, *, docker: Docker,
                 images: dict[str, Any], seccomp: Path, scanner: Path, scanner_sha: str,
                 journal: RunJournal, dependencies: WorkVolume | None = None) -> CmdResult:
    if repo_type not in ('r10-synthetic', 'python-unittest') or not 0 < timeout <= 300 or (repo_type == 'r10-synthetic' and dependencies is not None):
        return CmdResult(125, '', 'unsupported-test-profile')
    try:
        raw, before = pack_tree(repo_dir, exclude_generated=True)
        if scan_archive(raw, scanner, scanner_sha)['status'] != 'PASS':
            raise ValueError('test-staging-scan')
        volume = WorkVolume(docker, journal, images['helper']['image_id'], seccomp, raw)
        journal.transition('RUNNING')
        code, output = volume.run('test', images['test']['image_id'], 'test', 'none', 'python3',
                                  ['-I', '-c', TEST_CODE if repo_type == 'r10-synthetic' else PYTHON_TEST],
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
        return CmdResult(code, output.decode('utf-8', 'replace'), '')
    except subprocess.TimeoutExpired:
        failed(journal)
        return CmdResult(124, '', 'test-timeout')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        failed(journal)
        return CmdResult(125, '', 'test-sandbox-refused')
