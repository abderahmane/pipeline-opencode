"""R10 independent runner, currently restricted to a synthetic private worktree.

No V1 fallback, no provider, no real repository admission or publication.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
import time
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .v2_direct_sessions import agent_snapshot, independent_read
from .v2_docker import Docker, WorkVolume, host_env
from .v2_failure_detail import failure_detail
from .v2_gateway_run import GatewayRun, verify_ledger
from .v2_image_lock import load_lock
from .v2_output_guard import inspect_export, validate_archive
from .v2_pilot_profile import edit_config
from .v2_recovery import checkpoint, complete
from .v2_run_state import RunJournal
from .v2_staging import scan_archive
from .v2_test_sandbox import failed, scan_output
from .v2_worktree_guard import pack_tree

MODEL = 'pipeline-budget/developer'
PROMPT = 'Synthetic R10 task: change canary.txt from red to green using the edit tool only.'
FIRST_PROMPT = 'Synthetic R10 task: change canary.txt from red to amber using the edit tool only.'
FIX_PROMPT = 'Synthetic R10 test failed: change canary.txt from amber to green using the edit tool only.'
TRANSITIONS = {PROMPT: ('red', 'green'), FIRST_PROMPT: ('red', 'amber'), FIX_PROMPT: ('amber', 'green')}


@dataclass(frozen=True)
class PilotContext:
    worktree: Path
    evidence: Path
    lock: Path
    seccomp: Path
    scanner: Path
    scanner_sha: str
    authorize_synthetic: bool
    native_ecc_hooks: bool = False


CONTEXT: ContextVar[PilotContext | None] = ContextVar('r10_pilot', default=None)


def run_task_v2(repo_dir: Path, prompt: str, model: str, timeout: int, log_file: Path,
                max_tries: int = 1, retry_wait: float = 5,
                extra_env: Mapping[str, str] | None = None, config_overlay: Mapping[str, Any] | None = None,
                command: str | None = None, on_attempt: Callable[[int, int, int, float, str], None] | None = None,
                fallback: Any = None, fallback_report: dict[str, Any] | None = None,
                deadline_monotonic: float | None = None, *, profile: str = 'pipeline-edit') -> tuple[int, str]:
    ctx = CONTEXT.get()
    if (ctx is None or ctx.authorize_synthetic is not True or os.getenv('OPENCODE_RUNTIME') != 'v2'
            or repo_dir != ctx.worktree or repo_dir.resolve() != repo_dir or model != MODEL or prompt not in TRANSITIONS
            or type(max_tries) is not int or max_tries != 1 or profile != 'pipeline-edit' or not 0 < timeout <= 240
            or extra_env or config_overlay or command is not None or fallback is not None or fallback_report is not None
            or log_file.parent != ctx.evidence or log_file.exists()):
        return 125, 'v2-pilot-parameter-refused'
    if deadline_monotonic is not None:
        timeout = min(timeout, int(deadline_monotonic - time.monotonic()))
        if timeout <= 0:
            return 124, 'v2-deadline'
    before, after = TRANSITIONS[prompt]
    run_id = secrets.token_hex(12)
    started = time.monotonic()
    rc, text = 125, 'v2-run-refused'
    step = 'preflight'
    diagnostic: dict[str, Any] = {}
    try:
        host_env()
        lock = load_lock(ctx.lock, ctx.seccomp, ctx.scanner, ctx.scanner_sha)
        images = lock['images']
        docker = Docker()
        for image in images.values():
            docker.image(image['image_id'])
        raw, baseline = pack_tree(repo_dir, exclude_generated=True)
        if set(baseline['manifest']) != {'canary.txt'} or (repo_dir / 'canary.txt').read_text() != before:
            raise ValueError('synthetic-fixture-only')
        if scan_archive(raw, ctx.scanner, ctx.scanner_sha)['status'] != 'PASS':
            raise ValueError('input-secret-scan')
        token = secrets.token_urlsafe(48)
        nonce = 'V2_CANARY_' + secrets.token_hex(16)
        forbidden = (token.encode(), nonce.encode())
        with RunJournal(ctx.evidence / run_id, run_id) as journal:
            gateway = None
            try:
                step = 'work-volume'
                volume = WorkVolume(docker, journal, images['helper']['image_id'], ctx.seccomp, raw)
                step = 'gateway-start'
                gateway = GatewayRun(docker, images['gateway']['image_id'], run_id, token, nonce, ctx.seccomp, before=before, after=after)
                cfg = json.dumps(edit_config({'OPENCODE_RUNTIME': 'v2'}), sort_keys=True)
                journal.transition('RUNNING')
                step = 'agent-snapshot'
                observed: dict[str, Any] | None = {} if ctx.native_ecc_hooks else None
                code, output, snapshot = agent_snapshot(volume, images['agent']['image_id'], gateway.network,
                                                       cfg, prompt, token, timeout, forbidden, ecc_observation=observed)
                journal.transition('EXITED')
                if code:
                    raise ValueError('agent-failed')
                step = 'output-scan'
                scan_output(output, ctx.scanner, ctx.scanner_sha, forbidden=forbidden)
                step = 'gateway-evidence'
                ledger = gateway.evidence()
                verify_ledger(ledger)
                step = 'independent-session'
                session = independent_read(volume, images['agent']['image_id'], cfg, snapshot, ledger,
                                           ctx.scanner, ctx.scanner_sha, forbidden)
                journal.transition('EXPORTING')
                step = 'export'
                exported = volume.export()
                guard = inspect_export(exported, baseline['manifest'], baseline_modes=baseline['modes'])
                if (guard.get('ok') is not True or guard.get('changed') != ['canary.txt'] or guard.get('removed') != []
                        or any(marker in exported for marker in forbidden)
                        or scan_archive(exported, ctx.scanner, ctx.scanner_sha)['status'] != 'PASS'):
                    raise ValueError('export-refused')
                rows = {e.name: e.data for e in validate_archive(exported) if e.data is not None}
                if rows != {'canary.txt': after.encode()}:
                    raise ValueError('fixture-effect-missing')
                evidence = {'schema': 'r10-run/1', 'image': images['agent']['image_id'], 'lock_sha256': lock['content_key'],
                            'staging_sha256': hashlib.sha256(raw).hexdigest(), 'export_sha256': hashlib.sha256(exported).hexdigest(),
                            'ledger': ledger, 'session': session, 'guard': guard, 'scope': 'SYNTHETIC', 'qualified': False}
                if observed is not None:
                    from .v2_ecc_hooks import reconcile
                    evidence['ecc_native_hooks'] = reconcile(observed, ledger)
                step = 'checkpoint'
                checkpoint(journal, baseline, evidence, exported, lock['content_key'])
                step = 'apply'
                complete(journal, repo_dir, lock['content_key'], ctx.scanner, ctx.scanner_sha)
                step = 'cleanup'
                volume.remove_verified()
                rc, text = 0, 'synthetic edit verified'
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                diagnostic = {'step': step, 'journal_state': journal.row['state'], **failure_detail(exc)}
                failed(journal)
                rc, text = (124, 'v2-timeout') if isinstance(exc, subprocess.TimeoutExpired) else (125, 'v2-run-refused')
                if gateway is not None:
                    try:
                        diagnostic['gateway'] = gateway.diagnostic()
                    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                        diagnostic['gateway'] = {'available': False}
            finally:
                if gateway is not None:
                    gateway.close()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        if not diagnostic:
            diagnostic = {'step': step, **failure_detail(exc)}
        rc, text = 125, 'v2-run-refused'
    with log_file.open('x') as stream:
        stream.write(text + '\n')
        if diagnostic:
            stream.write(json.dumps(diagnostic, sort_keys=True) + '\n')
    if on_attempt is not None:
        on_attempt(1, 1, rc, time.monotonic() - started, model)
    return rc, text
