"""Reuse the historical DEV and autocorrection seams without enabling V1.

This is a one-task, local-only bridge. No tracker, forge, notification, push or
historical run_pipeline entrypoint is enabled by importing this module.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from .config import Config
from .git_ops import CmdResult
from .v2_callpaths import verify


class V1FallbackForbidden(RuntimeError):
    pass


def forbidden(*args: Any, **kwargs: Any) -> Any:
    raise V1FallbackForbidden('v1-fallback-forbidden')


@contextmanager
def rewired(runner: Callable[..., tuple[int, str]]) -> Iterator[Any]:
    """Patch loaded aliases by identity; restore them even on failure.

    The independent CLI is single-threaded. This is not a general-purpose
    monkeypatch for a running V1 service. Original modules remain byte-identical.
    """
    if os.getenv('OPENCODE_RUNTIME') != 'v2' or os.getenv('AGENT_RUNNER_URL') or not verify():
        raise V1FallbackForbidden('v2-bridge-preflight')
    from . import agent_runner, opencode_runner, pipeline, task_e2e, tests_runner
    original = opencode_runner.run_task
    denied = (opencode_runner.probe_model, opencode_runner._run_ai, task_e2e.run_task_e2e,
              agent_runner.run_remote, agent_runner.health, tests_runner.run_tests,
              pipeline.run_pipeline, pipeline._run_pipeline, pipeline._run_pipeline_locked)
    patches: list[tuple[Any, str, Any]] = []
    try:
        for name, module in tuple(sys.modules.items()):
            if module is None or not name.startswith('opencode_pipeline.'):
                continue
            for attr, value in tuple(vars(module).items()):
                replacement = runner if value is original else forbidden if any(value is item for item in denied) else None
                if replacement is not None:
                    patches.append((module, attr, value))
                    setattr(module, attr, replacement)
        if getattr(pipeline, 'run_task', None) is not runner or opencode_runner.run_task is not runner or getattr(pipeline, 'run_tests', None) is not forbidden:
            raise V1FallbackForbidden('v2-bridge-alias-missing')
        # No cached identity is allowed to escape in the loaded modules.
        for name, module in tuple(sys.modules.items()):
            if module is not None and name.startswith('opencode_pipeline.'):
                if any(value is original or any(value is item for item in denied) for value in vars(module).values()):
                    raise V1FallbackForbidden('v2-bridge-residual-alias')
        yield pipeline
    finally:
        for module, attr, value in reversed(patches):
            setattr(module, attr, value)


def local_config(evidence: Path, model: str) -> Config:
    """Only the fields consumed by the historical autocorrect seam, no env config."""
    return cast(Config, SimpleNamespace(timeout_test_sec=60, timeout_dev_sec=180,
                                        test_fix_max_attempts=1, test_fix_max_total_sec=240,
                                        ecc_enabled=False, ecc_invoke_commands=False,
                                        ecc_build_fix_enabled=False, ecc_model=None,
                                        ecc_model_build_fix=None, model_fix=model,
                                        log_dir=evidence / 'historical-logs'))


def drive(worktree: Path, evidence: Path, runner: Callable[..., tuple[int, str]],
          run_tests: Callable[[Path, str | None, int], CmdResult], first: str, fix: str, model: str) -> dict[str, Any]:
    """Run exactly one development attempt and the real V1 autocorrect function.

    The only permitted repo is the newly created synthetic worktree. The
    historical prompt is translated to the deterministic fixture instruction;
    this is not a real-provider adapter. Nonzero runner exits are never accepted
    even if the subsequent tests happen to return zero.
    """
    if worktree != evidence / 'synthetic-repo' or worktree.resolve() != worktree:
        raise V1FallbackForbidden('v2-bridge-worktree')
    calls: list[dict[str, Any]] = []
    test_codes: list[int] = []
    cfg = local_config(evidence, model)

    def guarded(repo: Path, prompt: str, chosen: str, timeout: int, log_file: Path, **kwargs: Any) -> tuple[int, str]:
        if repo != worktree or chosen != model or len(calls) >= 2:
            return 125, 'v2-bridge-refused'
        if not calls:
            if prompt != first or log_file != evidence / 'agent.log':
                return 125, 'v2-bridge-dev-refused'
            actual, actual_log = first, log_file
        else:
            if (not prompt.startswith('Les tests unitaires ont échoué') or not test_codes or test_codes[-1] != 1
                    or log_file.parent != cfg.log_dir):
                return 125, 'v2-bridge-fix-refused'
            actual, actual_log = fix, evidence / 'fix.log'
        code, output = runner(repo, actual, chosen, timeout, actual_log, **kwargs)
        calls.append({'phase': 'dev' if len(calls) == 0 else 'fix', 'exit': code})
        return code, output

    def tests(repo: Path, repo_type: str | None, timeout: int) -> CmdResult:
        if repo != worktree or repo_type != 'python':
            return CmdResult(125, '', 'v2-test-bridge-refused')
        result = run_tests(repo, repo_type, timeout)
        # An infrastructure failure must not be fed back as a code correction.
        if result.exit_code not in (0, 1):
            raise V1FallbackForbidden('v2-test-infrastructure-failure')
        test_codes.append(result.exit_code)
        return result

    with rewired(guarded) as pipeline:
        code, _ = pipeline._run_task_guarded(worktree, first, model, 180, evidence / 'agent.log')
        if code:
            return {'agent_exit': code, 'fix_exit': None, 'green': None, 'autocorrection_attempts': 0,
                    'historical_seams': True, 'calls': calls, 'test_codes': test_codes}
        outcome = pipeline._test_with_autocorrect(cfg, 'synthetic-repo', worktree, 'python', run_tests_exec=tests)
    return {'agent_exit': code, 'fix_exit': calls[1]['exit'] if len(calls) == 2 else None,
            'intermediate_test': test_codes[0] if test_codes else None,
            'green': outcome.result.exit_code, 'autocorrection_attempts': outcome.attempts,
            'historical_seams': True, 'calls': calls, 'test_codes': test_codes}
