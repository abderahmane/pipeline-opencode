"""V1 worker primitive for a future qualified isolated audit backend.

No CLI, no production caller. The worker reports runner observations ONLY;
its output is never proof of isolation, snapshot identity or cleanup. Those
must come from the trusted backend controlling the worker's OS sandbox.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from pathlib import Path

from . import agent_runner, budgets, cgroups, origin_runtime
from .config import Config
from .ecc import run_task_kwargs
from .ecc_parallel_supervisor import AuditRequest
from .opencode_runner import run_task


@dataclass(frozen=True)
class WorkerObservation:
    job_id: str
    model: str
    duration_sec: float
    exit_code: int
    output: str


def _readonly_mount(path: Path) -> bool:
    """Necessary but NOT sufficient: backend must verify entire mount tree."""
    try:
        return path.is_absolute() and path.resolve() == path and bool(os.statvfs(path).f_flag & os.ST_RDONLY)
    except OSError:
        return False


def observe_v1_attempt(repo_dir: Path, log_file: Path, config: Config,
                       request: AuditRequest) -> WorkerObservation | None:
    """Use the historical V1 runner, once, with no parent ledgers in this process.

    A fresh isolated worker has no ledger context; the coordinator owns both
    reservations and accounting. A read-only root check is only a second
    barrier. The backend must prove isolation and snapshot identity separately.
    A missing callback or inconsistent observation is not a receipt. A timeout
    with an observed attempt remains an infrastructure error, not a verdict.
    """
    if (budgets.ledger_summary() is not None or origin_runtime.summary() is not None
            or agent_runner.agent_url() or not cgroups.enabled() or not cgroups.required()
            or not _readonly_mount(repo_dir) or not _readonly_mount(repo_dir / '.git')):
        return None
    remaining = request.deadline - budgets.now()
    if not math.isfinite(remaining) or remaining < 1:
        return None
    timeout = min(config.ecc_secondary_timeout_sec, math.floor(remaining))
    if timeout < 1:
        return None
    observed: list[tuple[int, int, int, float, str]] = []

    def on_attempt(attempt: int, maximum: int, code: int, duration: float, model: str) -> None:
        observed.append((attempt, maximum, code, duration, model))

    code, output = run_task(repo_dir, request.prompt, request.model, timeout, log_file,
                            max_tries=1, fallback=None, command=request.command,
                            deadline_monotonic=request.deadline, on_attempt=on_attempt,
                            **run_task_kwargs(config))
    if len(observed) != 1:
        return None
    attempt, maximum, recorded_code, duration, model = observed[0]
    if (attempt != 1 or maximum != 1 or code != recorded_code or model != request.model
            or not math.isfinite(duration) or duration < 0 or budgets.now() > request.deadline):
        return None
    return WorkerObservation(request.job_id, model, duration, code, output)
