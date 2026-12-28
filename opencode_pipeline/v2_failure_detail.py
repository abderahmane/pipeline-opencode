"""Bounded failure metadata for host-side V2 diagnostics; never raw payloads."""
from __future__ import annotations

import re
import subprocess
from typing import Any

# Exact internal literals only. External exception strings may contain tokens,
# file paths, prompts or repository data and must not enter evidence.
_REASONS = frozenset('''
agent-cli-exit agent-process-exit agent-release-missing agent-exit-marker-invalid agent-failed agent-not-stopped agent-profile-not-allowed agent-container-role
snapshot-content-or-size snapshot-entry snapshot-total snapshot-trailer snapshot-empty snapshot-mutated snapshot-secret-scan
reader-session-id reader-detail reader-output-limit-or-token reader-not-ready reader-exit
external-ecc-command-profile external-ecc-command-scope external-ecc-command-identity external-ecc-command-template external-ecc-command-witness external-ecc-command-reader external-ecc-test-red external-ecc-test-green external-ecc-test-mutated-export
ecc-native-command-server ecc-native-command-session ecc-native-command-settlement ecc-native-command-not-registered ecc-native-command-launcher-mismatch ecc-native-command-not-succeeded ecc-native-command-identity ecc-native-command-content
fresh-ecc-joint-check-failed native-session-reconciliation direct-session-inventory direct-session-identity direct-assistant-identity
unexpected-subagent direct-ledger-result direct-ledger-mismatch direct-unattributed-response direct-real-tool-inventory
external-live-catalog external-live-agent-exit external-live-export external-relay-network external-relay-seccomp external-relay-attestation external-relay-not-ready
page-shape cursor-cycle cursor-invalid cursor-missing empty-page-with-cursor page-limit row-id-invalid-or-duplicate row-limit
native-candidate-scope native-candidate-mode native-dynamic-runtime-only native-guard-evidence native-provider-model native-provider-network native-agent-exit native-case-not-proved native-boundary-effect native-export-scan
forbidden-output-content output-limit output-secret-scan fixture-not-observed ledger-order ledger-count ledger-incomplete ledger-tool-witness
export-refused fixture-effect-missing synthetic-fixture-only input-secret-scan
ecc-hook-source ecc-hook-profile ecc-hook-evidence-size ecc-hook-setup ecc-hook-event ecc-hook-sequence ecc-hook-incomplete ecc-hook-ledger-mismatch
ecc-hook-probe-path ecc-hook-probe-identity ecc-hook-probe-evidence
ecc-evidence-input ecc-evidence-package-sha ecc-evidence-entries ecc-evidence-entry ecc-evidence-shape
ecc-evidence-summary ecc-evidence-lock ecc-evidence-probe ecc-evidence-run ecc-evidence-stage ecc-evidence-final-probe
capture-limit command-limits gateway-network gateway-attestation gateway-not-ready gateway-evidence gateway-evidence-not-quiescent external-delegation-accounting
container-attestation container-not-quiescent container-residual load-failed load-roundtrip volume-options volume-keeper-lost
image-identity-or-volumes image-lock-invalid image-lock-content image-evidence-changed image-evidence-mismatch image-role-unqualified
scanner-digest-mismatch scanner-identity scanner-report-shape scanner-report-missing-or-invalid
ambient-provider-or-docker-credentials docker-not-local inspect-shape export-failed unverified-volume-removal
checkpoint-binding checkpoint-digest checkpoint-export-digest checkpoint-fixture checkpoint-proof checkpoint-state-or-size
acceptance-resume-gates-required-binding acceptance-resume-gates-required-pilot acceptance-resume-gates-required-tdd acceptance-resume-gates-required-red-green
acceptance-resume-gates-required-review acceptance-resume-gates-required-security acceptance-resume-gates-required-shield acceptance-resume-gates-required-review-gate acceptance-resume-gates-required-acceptance acceptance-resume-gates-required-criteria acceptance-resume-gates-required-native acceptance-resume-gates-required-design
recovery-guard recovery-root recovery-secret-scan recovery-worktree-diverged recovery-volume-diverged recovery-resource-identity
'''.split()) | frozenset('docker-command-failed:' + op for op in (
    'context', 'inspect', 'image', 'volume', 'network', 'create', 'start', 'exec', 'wait', 'rm', 'logs'))


_SESSION_REASONS = frozenset('''
phase-or-active session-inventory session-linkage identity-or-terminal message-duplicate
message-identity tool-child-link notification-link ledger-attempt tool-ledger-mismatch
text-ledger-mismatch title-witness-mismatch unattributed-request missing-witness malformed-evidence
'''.split())
_TITLE_CHECKS = frozenset('''
unique_candidate request_before_result single_user user_text_present prompt_matches title_present
title_matches one_extra_response no_assistant_collision
'''.split())
_ROW_TYPES = frozenset(('idle', 'assistant', 'user', 'synthetic', 'error', 'agent-switched', 'model-switched'))
_OUTCOMES = frozenset(('succeeded', 'failed', 'cancelled', 'aborted', 'interrupted', 'pending', 'running'))
_IDENTITY_CHECKS = ('root', 'agent', 'model', 'provider', 'session_succeeded', 'idle_first', 'idle_succeeded')
_JOINT_REASONS = frozenset('''
ecc-pipeline-output-new ecc-pipeline-report-path ecc-pipeline-report-shape ecc-pipeline-report-mismatch
ecc-pipeline-outcome ecc-pipeline-run-path ecc-pipeline-run-terminal ecc-pipeline-missing-agent-evidence
ecc-pipeline-checkpoint ecc-pipeline-export ecc-pipeline-transition ecc-pipeline-export-manifest
ecc-pipeline-agent-count ecc-pipeline-test-count ecc-hook-probe-path ecc-hook-probe-identity ecc-hook-probe-evidence
'''.split())
_RUNNER_STEPS = frozenset('''
preflight work-volume gateway-start agent-snapshot output-scan gateway-evidence independent-session
export checkpoint apply cleanup
'''.split())


def _bool_checks(value: Any, allowed: Any) -> dict[str, bool]:
    if not isinstance(value, dict):
        return {}
    return {k: value[k] for k in allowed if type(value.get(k)) is bool}


def _labels(value: Any, allowed: frozenset[str]) -> list[str]:
    if not isinstance(value, list):
        return []
    return [v if isinstance(v, str) and v in allowed else 'other' for v in value[:32]]


def _clean_reconciliation(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    if isinstance(value.get('reasons'), list):
        result['reasons'] = sorted({v for v in value['reasons'] if isinstance(v, str) and v in _SESSION_REASONS})
    checks = _bool_checks(value.get('title_checks'), _TITLE_CHECKS)
    if checks:
        result['title_checks'] = checks
    for key in ('auxiliary_candidates', 'attributed_title_requests', 'unattributed_responses'):
        if type(value.get(key)) is int and 0 <= value[key] <= 100000:
            result[key] = value[key]
    sessions = value.get('session_checks')
    if isinstance(sessions, dict):
        safe_sessions: dict[str, Any] = {}
        for role in ('root', 'child'):
            session = sessions.get(role)
            if not isinstance(session, dict):
                continue
            safe: dict[str, Any] = _bool_checks(session, ('identity', 'terminal'))
            if isinstance(session.get('row_types'), list):
                safe['row_types'] = _labels(session['row_types'], _ROW_TYPES)
            if isinstance(session.get('idle_indices'), list):
                safe['idle_indices'] = [v for v in session['idle_indices'][:32] if type(v) is int and 0 <= v < 4096]
            if isinstance(session.get('idle_outcomes'), list):
                safe['idle_outcomes'] = _labels(session['idle_outcomes'], _OUTCOMES)
            if type(session.get('row_count')) is int and 0 <= session['row_count'] <= 4096:
                safe['row_count'] = session['row_count']
            if safe:
                safe_sessions[role] = safe
        if safe_sessions:
            result['session_checks'] = safe_sessions
    return result


class SessionReconciliationError(ValueError):
    """Preserve bounded failed predicates, never the messages or ledger."""

    def __init__(self, report: dict[str, Any]):
        super().__init__('native-session-reconciliation')
        self.diagnostic = _clean_reconciliation(report)


class JointQualificationError(ValueError):
    """Keep the failing joint proof classification across the packaging gate."""

    def __init__(self, summary: dict[str, Any]):
        super().__init__('fresh-ecc-joint-check-failed')
        self.diagnostic = safe_joint_diagnostic(summary)


class SessionIdentityError(ValueError):
    """Fixed boolean evidence only, no raw session or model data."""

    def __init__(self, checks: dict[str, bool]):
        super().__init__('direct-session-identity')
        self.checks = dict(checks)


class CommandOutcomeError(ValueError):
    """A failed native command, with bounded metadata only."""

    def __init__(self, diagnostic: dict[str, Any]):
        super().__init__('ecc-native-command-not-succeeded')
        self.diagnostic = diagnostic


class AgentExit(ValueError):
    """Only a fixed internal label and a bounded process exit code."""

    def __init__(self, reason: str, code: int):
        super().__init__(reason)
        self.code = code
        self.agent_diagnostic: dict[str, Any] = {}
        self.gateway_diagnostic: dict[str, Any] = {}
        self.command_diagnostic: dict[str, Any] = {}


# Fixed classifications, not snippets of the agent's untrusted output. Even
# JSON errors may contain prompts, tokens or source code in nested fields.
_AGENT_MARKERS = {
    'native-guard-setup': ('native-guard-setup',),
    'native-guard-log-open': ('native-guard-log-open',),
    'native-guard-options': ('native-guard-options',),
    'native-guard-model': ('native-guard-model',),
    'native-guard-session-hooks': ('native-guard-session-hooks',),
    'native-guard-tool-hook': ('native-guard-tool-hook',),
    'native-guard-report': ('native-guard-report',),
    'native-preflight-network': ('native-preflight-network',),
    'native-preflight-catalog': ('native-preflight-catalog',),
    'native-preflight-auth': ('native-preflight-auth',),
    'native-command-server-startup': ('native-command-server-startup',),
    'native-command-guard-proof': ('native-command-guard-proof',),
    'native-preflight-config': ('native-preflight-config',),
    'native-price-unverified': ('native-price-unverified',),
    'native-model-mismatch': ('native-model-mismatch',),
    'native-budget-exhausted': ('native-budget-exhausted',),
    'native-request-refused': ('native-request-refused',),
    'native-read-outside-work': ('native-read-outside-work',),
    'native-protected-path': ('native-protected-path',),
    'native-tool-protected': ('native-tool-protected',),
    'native-unsupported-transport': ('native-unsupported-transport',),
    'gateway-request-rejected': ('requête ou modèle interdit',),
    'gateway-unauthorized': ('unauthorized',),
    'gateway-budget-denied': ('budget ou route épuisés',),
    'gateway-upstream-refused': ('refus amont; aucun replay',),
    'gateway-transport-uncertain': ('transport incertain; aucun replay',),
    'provider-rate-limited': ('freeusagelimiterror', 'too many requests', 'ratelimiterror'),
    'config-invalid': ('configinvaliderror', 'configvalidationerror', 'invalid configuration'),
    'model-not-found': ('providermodelnotfounderror', 'modelnotfounderror', 'model not found'),
    'plugin-load-failed': ('pluginloaderror', 'failed to load plugin', 'failed to install plugin'),
    'module-not-found': ('cannot find module', 'modulenotfounderror', 'module_not_found'),
    'permission-denied': ('permission denied', 'eacces', 'eperm'),
    'network-error': ('econnrefused', 'enotfound', 'connection refused', 'fetch failed'),
    'read-only-filesystem': ('read-only file system', 'erofs'),
    'native-preflight-exit': ('preflight-exit=',),
    'native-evidence-missing': ('evidence-missing',),
    'native-evidence-invalid': ('evidence-invalid',),
}
_TRANSPORT_REASONS = frozenset("""
    native-price-unverified native-model-mismatch native-budget-exhausted native-request-refused native-guard-setup native-read-outside-work native-unsupported-transport native-protected-path native-tool-protected
    direct-provider-request direct-provider-catalog-unavailable direct-provider-catalog-deadline
    direct-provider-catalog-size direct-provider-catalog-duplicate-key direct-provider-catalog-nonfinite
    direct-provider-price-unverified direct-provider-deadline
    real-provider-secret-in-request real-provider-secret-in-response real-provider-tool-shape
    real-provider-tool-duplicate real-provider-message real-provider-unadvertised-tool
    real-provider-path real-provider-arguments real-provider-read-arguments real-provider-read-range
    real-provider-edit-arguments real-provider-edit-content real-provider-tool-forbidden
    real-provider-choice real-provider-legacy-call real-provider-call-type real-provider-deadline
    groq-pacing-active groq-pacing-clock groq-pacing-deadline groq-pacing-charge groq-pacing-attempt
    external-live-route external-live-request-size external-live-catalog external-live-deadline external-live-http
    external-live-fallback external-live-identity external-live-cache-or-route external-live-model external-live-usage
    external-live-choice external-live-tool-shape external-live-finish external-live-response-id external-live-secret external-live-required-read
    gateway-local-quota-exhausted gateway-key gateway-response-encoding gateway-response-bound gateway-duplicate-header
    gateway-secret-echo gateway-catalog gateway-ledger-status gateway-ledger-result gateway-ledger-attempt
    ambiguous-choice message-shape json-size json-duplicate-key json-nonfinite
""".split())
_TRANSPORT_LABELS = _TRANSPORT_REASONS | {'transport-timeout', 'transport-connection-error',
                                        'upstream-response-invalid', 'transport-unclassified'}


class CatalogHTTPError(ValueError):
    def __init__(self, status: int):
        super().__init__('direct-provider-catalog-unavailable')
        self.status = status


def transport_diagnostic(exc: Exception) -> dict[str, Any]:
    # The catalog status is distinct from the completion HTTP status.
    reason = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], str) else None
    label = reason if reason in _TRANSPORT_REASONS else {
        'Timeout': 'transport-timeout', 'ConnectTimeout': 'transport-timeout',
        'ReadTimeout': 'transport-timeout', 'TimeoutError': 'transport-timeout',
        'ConnectionError': 'transport-connection-error', 'ProxyError': 'transport-connection-error',
        'SSLError': 'transport-connection-error', 'IncompleteResponse': 'upstream-response-invalid',
    }.get(type(exc).__name__, 'transport-unclassified')
    row: dict[str, Any] = {'reason': label}
    if isinstance(exc, CatalogHTTPError) and type(exc.status) is int and 100 <= exc.status <= 599:
        row['catalog_http_status'] = exc.status
    return row


def agent_output_diagnostic(raw: bytes) -> dict[str, Any]:
    # Search only in memory; never return the matching text or arbitrary JSON.
    content = raw.decode('utf-8', errors='replace').casefold()
    row: dict[str, Any] = {'output_received': bool(raw), 'categories': sorted(
        k for k, markers in _AGENT_MARKERS.items() if any(m in content for m in markers))}
    exits = re.findall(r'(?m)^native-guard-setup preflight-exit=([0-9]{1,3})\s*$', content)
    if exits and 1 <= int(exits[-1]) <= 255:
        row['preflight_exit_code'] = int(exits[-1])
    return row


def gateway_rows_diagnostic(rows: list[dict[str, Any]]) -> dict[str, Any]:
    results = [r for r in rows if r.get('event') == 'result']
    codes = sorted({r['http_status'] for r in results if type(r.get('http_status')) is int
                    and 100 <= r['http_status'] <= 599})
    transport = [r['transport_diagnostic'] for r in results if isinstance(r.get('transport_diagnostic'), dict)]
    return {'available': True, 'requests': sum(r.get('event') == 'request' for r in rows),
            'results': len(results), 'successful': sum(r.get('status') == 'ok' for r in results),
            'http_statuses': codes, 'transport_errors': transport}


_PARTIAL_BOOL_FLAGS = frozenset(('delegation_issued', 'tool_issued', 'tool_result'))
_PARTIAL_INT_FLAGS = frozenset(('child_requests', 'errors', 'in_flight'))


def _clean_gateway(gateway: dict[str, Any]) -> dict[str, Any]:
    """Allowlisted gateway counters, shared by full and partial diagnostics."""
    clean: dict[str, Any] = {}
    if type(gateway.get('available')) is bool:
        clean['available'] = gateway['available']
    for k in ('requests', 'results', 'successful', 'relay_responses', 'relay_4xx', 'relay_5xx',
              'budget_calls', 'budget_active', 'in_flight', 'fixture_errors', 'child_requests'):
        if type(gateway.get(k)) is int and gateway[k] >= 0:
            clean[k] = gateway[k]
    for key in ('http_statuses', 'relay_http_statuses'):
        if isinstance(gateway.get(key), list):
            clean[key] = sorted({v for v in gateway[key] if type(v) is int and 100 <= v <= 599})
    for key in ('budget_expired', 'tool_issued', 'tool_result', 'delegation_issued', 'read_seen'):
        if type(gateway.get(key)) is bool:
            clean[key] = gateway[key]
    if isinstance(gateway.get('transport_errors'), list):
        clean['transport_errors'] = []
        for row in gateway['transport_errors']:
            if not isinstance(row, dict) or not isinstance(row.get('reason'), str) or row['reason'] not in _TRANSPORT_LABELS:
                continue
            item = {'reason': row['reason']}
            if type(row.get('catalog_http_status')) is int and 100 <= row['catalog_http_status'] <= 599:
                item['catalog_http_status'] = row['catalog_http_status']
            if item not in clean['transport_errors']:
                clean['transport_errors'].append(item)
    return clean


def safe_diagnostics(value: Any) -> dict[str, Any]:
    """Revalidate before crossing CLI/Actions boundary; no free-text fields."""
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    agent = value.get('agent')
    if isinstance(agent, dict):
        clean: dict[str, Any] = {}
        if type(agent.get('output_received')) is bool:
            clean['output_received'] = agent['output_received']
        if isinstance(agent.get('categories'), list):
            clean['categories'] = sorted({v for v in agent['categories'] if isinstance(v, str) and v in _AGENT_MARKERS})
        if type(agent.get('preflight_exit_code')) is int and 1 <= agent['preflight_exit_code'] <= 255:
            clean['preflight_exit_code'] = agent['preflight_exit_code']
        if clean:
            result['agent'] = clean
    command = value.get('command')
    if isinstance(command, dict):
        clean = {}
        for key, allowed in (
            ('first_type', ('idle', 'assistant', 'user', 'synthetic', 'error', 'other', 'missing')),
            ('first_outcome', ('succeeded', 'failed', 'cancelled', 'aborted', 'interrupted', 'pending', 'running', 'other', 'missing')),
            ('assistant_finish', ('stop', 'tool-calls', 'length', 'error', 'other', 'missing')),
        ):
            if isinstance(command.get(key), str) and command[key] in allowed:
                clean[key] = command[key]
        for key in ('row_count', 'assistant_count', 'idle_count', 'error_count'):
            if type(command.get(key)) is int and 0 <= command[key] <= 100000:
                clean[key] = command[key]
        if isinstance(command.get('error_categories'), list):
            clean['error_categories'] = sorted({v for v in command['error_categories']
                                                if isinstance(v, str) and v in _AGENT_MARKERS})
        settlement = _bool_checks(command.get('settlement_checks'),
                                  ('active_empty', 'terminal', 'notification', 'final_response',
                                   'marker_match', 'ledger_match', 'post_notification'))
        if settlement:
            clean['settlement_checks'] = settlement
        if clean:
            result['command'] = clean
    gateway = value.get('gateway')
    if isinstance(gateway, dict):
        clean = _clean_gateway(gateway)
        if clean:
            result['gateway'] = clean
    partial = value.get('partial_gateway')
    if isinstance(partial, dict):
        clean = _clean_gateway(partial)
        flags = partial.get('flags')
        if isinstance(flags, dict):
            safe_flags: dict[str, Any] = {}
            for key, val in flags.items():
                if key in _PARTIAL_BOOL_FLAGS and type(val) is bool:
                    safe_flags[key] = val
                elif key in _PARTIAL_INT_FLAGS and type(val) is int and 0 <= val <= 100000:
                    safe_flags[key] = val
            if safe_flags:
                clean['flags'] = safe_flags
        if clean:
            result['partial_gateway'] = clean
    identity = _bool_checks(value.get('identity_checks'), _IDENTITY_CHECKS)
    if identity:
        result['identity_checks'] = identity
    reconciliation = _clean_reconciliation(value.get('session_reconciliation'))
    if reconciliation:
        result['session_reconciliation'] = reconciliation
    reason = value.get('reason')
    if isinstance(reason, str) and (reason in _REASONS or reason in ('unclassified', 'timeout')):
        result['reason'] = reason
    if type(value.get('exit_code')) is int and -255 <= value['exit_code'] <= 255:
        result['exit_code'] = value['exit_code']
    return result


def safe_runner_failure(value: Any) -> dict[str, Any]:
    result = safe_diagnostics(value)
    if isinstance(value, dict) and isinstance(value.get('step'), str) and value['step'] in _RUNNER_STEPS:
        result['step'] = value['step']
    return result


def safe_joint_diagnostic(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    reason = value.get('reason')
    if isinstance(reason, str) and reason in _JOINT_REASONS:
        result['reason'] = reason
    pilot = value.get('pilot')
    if isinstance(pilot, dict):
        clean: dict[str, Any] = {}
        for key in ('red', 'agent_exit', 'fix_exit', 'intermediate_test', 'green', 'autocorrection_attempts'):
            if type(pilot.get(key)) is int and -255 <= pilot[key] <= 255:
                clean[key] = pilot[key]
        if isinstance(pilot.get('test_codes'), list) and len(pilot['test_codes']) <= 8:
            if all(type(code) is int and -255 <= code <= 255 for code in pilot['test_codes']):
                clean['test_codes'] = pilot['test_codes']
        if clean:
            result['pilot'] = clean
    failures = value.get('runner_failures')
    if isinstance(failures, dict):
        safe = {phase: safe_runner_failure(failures.get(phase)) for phase in ('dev', 'fix')}
        if any(safe.values()):
            result['runner_failures'] = {phase: detail for phase, detail in safe.items() if detail}
    return result


def failure_detail(exc: BaseException) -> dict[str, Any]:
    reason = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], str) else None
    result: dict[str, Any] = {'error': type(exc).__name__, 'reason': reason if reason in _REASONS else 'unclassified'}
    if isinstance(exc, SessionIdentityError):
        result['identity_checks'] = {k: exc.checks[k] for k in (
            'root', 'agent', 'model', 'provider', 'session_succeeded', 'idle_first', 'idle_succeeded')
            if k in exc.checks and type(exc.checks[k]) is bool}
    if isinstance(exc, SessionReconciliationError):
        result['session_reconciliation'] = _clean_reconciliation(exc.diagnostic)
    if isinstance(exc, JointQualificationError):
        result['joint'] = safe_joint_diagnostic(exc.diagnostic)
    if isinstance(exc, CommandOutcomeError):
        result.update(safe_diagnostics({'command': exc.diagnostic}))
    if isinstance(exc, AgentExit) and type(exc.code) is int and -255 <= exc.code <= 255:
        result['exit_code'] = exc.code
        result.update(safe_diagnostics({'agent': exc.agent_diagnostic, 'gateway': exc.gateway_diagnostic,
                                        'command': exc.command_diagnostic}))
    if isinstance(exc, subprocess.TimeoutExpired):
        result['reason'] = 'timeout'
    if isinstance(exc, OSError) and type(exc.errno) is int:
        result['errno'] = exc.errno
    return result
