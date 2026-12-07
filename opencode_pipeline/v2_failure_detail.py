"""Bounded failure metadata for host-side V2 diagnostics; never raw payloads."""
from __future__ import annotations

import subprocess
from typing import Any

# Exact internal literals only. External exception strings may contain tokens,
# file paths, prompts or repository data and must not enter evidence.
_REASONS = frozenset('''
agent-cli-exit agent-process-exit agent-release-missing agent-exit-marker-invalid agent-failed agent-not-stopped agent-profile-not-allowed agent-container-role
snapshot-content-or-size snapshot-entry snapshot-total snapshot-trailer snapshot-empty snapshot-mutated snapshot-secret-scan
reader-session-id reader-detail reader-output-limit-or-token reader-not-ready reader-exit
native-session-reconciliation direct-session-inventory direct-session-identity direct-assistant-identity
unexpected-subagent direct-ledger-result direct-ledger-mismatch direct-unattributed-response
page-shape cursor-cycle cursor-invalid cursor-missing empty-page-with-cursor page-limit row-id-invalid-or-duplicate row-limit
native-agent-exit native-case-not-proved native-boundary-effect native-export-scan
forbidden-output-content output-limit output-secret-scan fixture-not-observed ledger-order ledger-count ledger-incomplete ledger-tool-witness
export-refused fixture-effect-missing synthetic-fixture-only input-secret-scan
capture-limit command-limits gateway-network gateway-attestation gateway-not-ready gateway-evidence
container-attestation container-not-quiescent container-residual load-failed load-roundtrip volume-options volume-keeper-lost
image-identity-or-volumes image-lock-invalid image-lock-content image-evidence-changed image-evidence-mismatch image-role-unqualified
scanner-digest-mismatch scanner-identity scanner-report-shape scanner-report-missing-or-invalid
ambient-provider-or-docker-credentials docker-not-local inspect-shape export-failed unverified-volume-removal
checkpoint-binding checkpoint-digest checkpoint-export-digest checkpoint-fixture checkpoint-proof checkpoint-state-or-size
recovery-guard recovery-root recovery-secret-scan recovery-worktree-diverged recovery-volume-diverged recovery-resource-identity
'''.split()) | frozenset('docker-command-failed:' + op for op in (
    'context', 'inspect', 'image', 'volume', 'network', 'create', 'start', 'exec', 'wait', 'rm', 'logs'))


class SessionIdentityError(ValueError):
    """Fixed boolean evidence only, no raw session or model data."""

    def __init__(self, checks: dict[str, bool]):
        super().__init__('direct-session-identity')
        self.checks = dict(checks)


class AgentExit(ValueError):
    """Only a fixed internal label and a bounded process exit code."""

    def __init__(self, reason: str, code: int):
        super().__init__(reason)
        self.code = code


def failure_detail(exc: BaseException) -> dict[str, Any]:
    reason = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], str) else None
    result: dict[str, Any] = {'error': type(exc).__name__, 'reason': reason if reason in _REASONS else 'unclassified'}
    if isinstance(exc, SessionIdentityError):
        result['identity_checks'] = {k: exc.checks[k] for k in (
            'root', 'agent', 'model', 'provider', 'session_succeeded', 'idle_first', 'idle_succeeded')
            if k in exc.checks and type(exc.checks[k]) is bool}
    if isinstance(exc, AgentExit) and type(exc.code) is int and -255 <= exc.code <= 255:
        result['exit_code'] = exc.code
    if isinstance(exc, subprocess.TimeoutExpired):
        result['reason'] = 'timeout'
    if isinstance(exc, OSError) and type(exc.errno) is int:
        result['errno'] = exc.errno
    return result
