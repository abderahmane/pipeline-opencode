"""Host-observed RED/GREEN loop on a separate disposable checkout."""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any, cast

from .v2_apply import apply_verified
from .v2_docker import Docker
from .v2_new_files import is_test_addition, native_candidate_changes
from .v2_output_guard import inspect_export
from .v2_progress import ProgressCallback, emit
from .v2_real_git import prepare
from .v2_run_state import RunJournal
from .v2_test_sandbox import run_tests_v2


def test_only(raw: bytes, baseline: dict[str, Any], profile: str) -> dict[str, str]:
    guard = inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes'])
    added = native_candidate_changes(guard, baseline['manifest'], baseline['modes'], profile=profile)
    if not added or set(cast(list[str], guard['changed'])) != set(added) or not all(is_test_addition(p) for p in added):
        raise ValueError('tdd-not-test-only')
    manifest = cast(dict[str, str], guard['manifest'])
    return {p:manifest[p] for p in added}


def observed_failure(text: str, paths: tuple[str, ...]) -> bool:
    """Require test-runner failure evidence for a newly added test; not merely rc=1.

    Syntax errors, missing dependencies and empty collection are inconclusive.
    This remains an observation, not a proof that the test is semantically sound.
    """
    if re.search(r'(?i)(SyntaxError:|ModuleNotFoundError:|Cannot find module|no tests found|command not found|error during collection)', text):
        return False
    # Tie the failure header to the new file, not a PASS for that file plus
    # an unrelated failure elsewhere in the suite.
    for line in text.splitlines():
        if not re.match(r'(?i)^\s*(?:FAIL(?:ED)?[ :]|not ok\b)',line):
            continue
        for path in paths:
            for label in (path, Path(path).name, Path(path).stem):
                if re.search(r'(?<![\w.-])'+re.escape(label)+r'(?![\w-])',line):
                    return True
    return False



def red(source: Path, commit: str, out: Path, raw: bytes, baseline: dict[str, Any],
        profile: str, timeout: int, docker: Docker, images: dict[str, Any], seccomp: Path,
        scanner: Path, scanner_sha: str, progress: ProgressCallback | None, *,
        characterization: bool = False) -> tuple[dict[str, str], list[dict[str, Any]], str]:
    frozen = test_only(raw, baseline, profile)
    red_out = out/'tdd-red'
    check = prepare(source, commit, red_out, scanner, scanner_sha)
    if check['baseline'] != baseline:
        raise ValueError('tdd-baseline-changed')
    rows: list[dict[str, Any]] = []
    def run(kind: str, phase: str, *, required_new_tests: tuple[str, ...] = ()) -> int:
        emit(progress,phase)
        rid=secrets.token_hex(12)
        with RunJournal(out/rid,rid) as journal:
            result=run_tests_v2(red_out/'candidate',profile,timeout,docker=docker,images=images,seccomp=seccomp,scanner=scanner,scanner_sha=scanner_sha,journal=journal,required_new_tests=required_new_tests)
        rows.append({'kind':kind,'status':'PASS' if result.exit_code==0 else 'FAIL','exit':result.exit_code,'text':result.stdout+'\n'+result.stderr})
        return result.exit_code
    if run('tdd_baseline','TDD_BASELINE') != 0:
        return {}, rows, 'BASELINE_NOT_GREEN'
    apply_verified(red_out/'candidate',raw,baseline)
    exit_code=run('characterization_tests' if characterization else 'tdd_red','CHARACTERIZATION_TESTS' if characterization else 'TDD_RED',required_new_tests=tuple(frozen))
    if characterization:
        return (frozen if exit_code == 0 else {}), rows, ('CHARACTERIZATION_GREEN_OBSERVED' if exit_code == 0 else 'CHARACTERIZATION_FAILED')
    # Exit 1 records an observed failing suite, not proof of a particular
    # assertion failure; infrastructure and timeout codes never count as RED.
    if exit_code == 0:
        # Keep the exact test snapshot even when it already passes. Only an
        # explicitly selected characterization workflow may accept this result.
        return frozen,rows,'RED_NOT_OBSERVED'
    if exit_code != 1 or not observed_failure(rows[-1]['text'],tuple(frozen)):
        return {},rows,'RED_NOT_OBSERVED'
    return frozen,rows,'RED_OBSERVED'
