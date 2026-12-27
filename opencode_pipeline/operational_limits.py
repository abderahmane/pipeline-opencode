"""Trusted operator limits. Empty JSON preserves all historical defaults.

Never accept this environment from issue text, target source or generated code.
Protocol identities, privilege controls and authorization are not parameters.
"""
from __future__ import annotations

import json
import math
import os
import sys
from functools import lru_cache
from typing import TypeVar

ENV = "OPENCODE_LIMITS_JSON"
N = TypeVar("N", int, float)
_WARNED: set[str] = set()
DEFAULTS: dict[str, int | float] = {
    'acceptance.max_diff_chars': 40000,
    'acceptance.max_evidence_chars': 400,
    'acceptance.verify_tries': 2,
    'agent_runner.default_timeout_sec': 3600,
    'agent_runner.http_margin_sec': 60,
    'agent_runner.max_response_bytes': 67108864,
    'agent_server.default_ai_quiet_sec': 120.0,
    'agent_server.default_ai_stall_sec': 300.0,
    'agent_server.default_connections': 8,
    'agent_server.default_flutter_test_max_sec': 600.0,
    'agent_server.default_read_timeout': 5.0,
    'agent_server.default_request_deadline': 15.0,
    'agent_server.default_write_timeout': 10.0,
    'agent_server.heartbeat_sec': 30,
    'agent_server.max_timeout_sec': 86400,
    'azure_repos_client.max_pages': 10,
    'bitbucket_client.max_pages': 10,
    'budgets.max_ledger_calls': 400,
    'config.max_group_size': 5,
    'design_review.max_finding_chars': 400,
    'design_review.max_findings': 15,
    'design_review.max_plan_chars': 8000,
    'design_review.max_task_chars': 6000,
    'design_review.report_plan_chars': 3000,
    'design_review.tries': 2,
    'git_ops.push_max_attempts': 3,
    'git_ops.push_retry_max_sec': 30.0,
    'git_ops.push_retry_wait_sec': 2.0,
    'gitea_client.max_pages': 10,
    'github_client.max_attempts': 3,
    'github_client.max_pages': 10,
    'github_client.max_wait_sec': 60.0,
    'gitlab_client.max_criteria': 20,
    'gitlab_client.max_criterion_chars': 500,
    'gitlab_client.max_pages': 20,
    'gitlab_client.mr_max_attempts': 3,
    'gitlab_client.retry_after_max_sec': 60.0,
    'gitlab_client.retry_backoff_factor': 2.0,
    'gitlab_client.retry_base_sec': 2.0,
    'gitlab_client.retry_jitter': 0.25,
    'jira_client.max_comment': 32000,
    'jira_client.max_pages': 20,
    'log_viewer.attempts_max_records': 2000,
    'log_viewer.max_attempts_cached': 50,
    'log_viewer.max_download_bytes': 67108864,
    'log_viewer.max_events': 240,
    'log_viewer.max_history_bytes': 67108864,
    'log_viewer.max_log_bytes': 8388608,
    'log_viewer.request_timeout_ms': 10000,
    'pipeline.max_test_log_bytes': 67108864,
    'retry.max_wait_sec': 60.0,
    'security_scan.max_findings_shown': 15,
    'security_scan.max_message': 240,
    'security_scan.max_targets': 300,
    'task_e2e_evidence.max_attachments': 100,
    'task_e2e_evidence.max_bytes': 2097152,
    'task_e2e_evidence.max_images': 3,
    'task_e2e_evidence.max_report': 4194304,
    'task_trackers.max_note': 4000,
    'task_trackers.max_tasks': 500,
    'telegram_client.retry_after_max_sec': 30.0,
    'tests_runner.extra_checks_max': 5,
    'tests_runner.max_manifest_bytes': 52428800,
    'v2_actions.clone_timeout': 180,
    'v2_actions_prepare.pull_timeout': 1800,
    'v2_actions_prepare.copy_timeout': 120,
    'v2_actions_prepare.catalog_timeout': 120,
    'v2_actions_prepare.build_timeout': 1800,
    'v2_actions_prepare.save_timeout': 900,
    'v2_actions_prepare.smoke_timeout': 30,
    'v2_actions_node_deps.download_timeout': 30,
    'v2_actions_node_deps.download_attempts': 3,
    'v2_actions_node_deps.retry_delay': 5,
    'v2_native_provider.command_startup_mode': 2,
    'v2_native_provider.command_ready_seconds': 60,
    'v2_native_provider.preflight_attempts': 3,
    'v2_native_provider.preflight_retry_delay': 2,
    'v2_real_publish.retry_after_max_sec': 60,
    'v2_actions_node_deps.max_manifest_bytes': 8388608,
    'v2_actions.compose_timeout': 90,
    'v2_actions.pull_timeout': 600,
    'v2_actions.supervisor_min_seconds': 900,
    'v2_actions_node_deps.max_tarball': 134217728,
    'v2_actions_node_deps.max_total': 536870912,
    'v2_auto_scope.max_scope_bytes': 16000,
    'v2_budget.max_calls': 10000,
    'v2_budget.max_fallback_models': 5,
    'v2_budget.max_seconds': 86400,
    'v2_confinement.cpus': 2,
    'v2_confinement.fsize': 67108864,
    'v2_confinement.home_tmp_bytes': 268435456,
    'v2_confinement.max_cpus': 8,
    'v2_confinement.max_fsize': 134217728,
    'v2_confinement.max_memory': 8589934592,
    'v2_confinement.max_pids': 512,
    'v2_confinement.memory': 1073741824,
    'v2_confinement.nofile': 1024,
    'v2_confinement.pids': 128,
    'v2_confinement.tmp_bytes': 134217728,
    'v2_contract.max_json': 8388608,
    'v2_ecc_local.max_native_seconds': 7200,
    'v2_external_gateway.daily_calls': 3,
    'v2_external_gateway.max_output': 256,
    'v2_external_gateway.max_response': 2097152,
    'v2_external_gateway.native_daily_calls': 1000,
    'v2_external_gateway.native_reservation': 32768,
    'v2_external_gateway.other_native_daily_calls': 6,
    'v2_external_gateway.reservation': 2048,
    'v2_external_gateway.timeout': 45,
    'v2_external_live.groq_local_rpm': 8,
    'v2_external_live.groq_local_tpm': 7000,
    'v2_external_live.groq_min_gap': 8,
    'v2_external_live.groq_native_output': 4096,
    'v2_external_live.groq_preflight_seconds': 180,
    'v2_external_live.groq_relay_seconds': 180,
    'v2_external_live.groq_stage_seconds': 600,
    'v2_external_live.groq_window': 62,
    'v2_external_live.max_input_bytes': 65536,
    'v2_external_live.native_output': 1024,
    'v2_gateway.max_body': 2000000,
    'v2_gateway.max_response': 8000000,
    'v2_output_guard.max_archive': 83886080,
    'v2_output_guard.max_entries': 20000,
    'v2_output_guard.max_file': 16777216,
    'v2_output_guard.max_total': 67108864,
    'v2_r13_issue_controller.max_calls': 25,
    'v2_r13_issue_gateway.max_issue_paths': 128,
    'v2_r13_issue_gateway.max_path_enum_bytes': 16384,
    'v2_r13_private_transport.call_cap': 50,
    'v2_real_flow.max_task_bytes': 32000,
    'v2_real_git.max_diagnostics_bytes': 6144,
    'v2_real_publish.http_timeout': 25,
    'v2_real_publish.max_issue_bytes': 24000,
    'v2_response_protocol.max_response': 131072,
    'v2_run_state.volume_margin': 67108864,
    'v2_run_state.volume_max': 268435456,
    'v2_semantic_scope.max_contract_bytes': 32000,
    'v2_semantic_scope.max_scope_segments': 8,
    'v2_semantic_scope.max_segment_bytes': 24000,
    'v2_session_audit.max_pages': 128,
    'v2_session_audit.max_rows': 4096,
    'v2_staging.max_scan_file': 8388608,
    'v2_test_sandbox.max_log': 262144,
    'v2_test_sandbox.max_test_timeout': 300,
    'v2_worktree_guard.max_depth': 64,
    'v2_worktree_guard.max_entries': 200000,
    'v2_ext_architecture.default_max_files': 20000,
    'v2_ext_architecture.default_max_source_bytes': 1048576,
    'v2_ext_architecture.max_entries': 200000,
    'v2_ext_architecture.max_total_source_bytes': 67108864,
    'v2_ext_central_config.architecture_timeout_ceiling': 120,
    'v2_ext_dependencies.max_entries': 100000,
    'v2_ext_dependencies.max_file': 16777216,
    'v2_ext_dependencies.max_files': 2000,
    'v2_ext_dependencies.max_rows': 100000,
    'v2_ext_dependencies.max_total': 67108864,
    'v2_ext_direct.max_calls': 12,
    'v2_ext_direct.max_seconds': 600,
    'v2_ext_direct.max_task_bytes': 32000,
    'v2_ext_gitlab_live.max_task_bytes': 8000,
    'v2_ext_gitlab_live.min_calls': 4,
    'v2_ext_issue_intake.max_packet': 262144,
    'v2_ext_issue_intake.max_response': 524288,
    'v2_ext_issue_intake.timeout_ceiling': 60,
    'v2_ext_operational_runner.max_requests_ceiling': 4096,
    'v2_ext_operational_runner.max_state': 1048576,
    'v2_ext_operational_runner.poll_cycles_ceiling': 1000,
    'v2_ext_performance.max_bytes': 8388608,
    'v2_ext_performance.max_events': 20000,
    'v2_ext_performance.min_sample': 20,
    'v2_ext_routing.max_input': 65536,
    'v2_ext_routing.max_quote_age': 300,
    'v2_ext_runner_resume.max_attempts': 256,
    'v2_ext_runner_resume.max_bytes': 4194304,
    'v2_real_publish.http_attempts': 3,
    'v2_real_publish.retry_delay': 5,
}

# Non-overridable outer safety envelope. Operational values remain adjustable
# inside it; these ceilings are controller invariants, never data from an issue.
ABSOLUTE_CEILINGS = {
    'v2_actions_node_deps.download_attempts': 10,
    'v2_actions_node_deps.retry_delay': 60,
    'v2_actions_node_deps.download_timeout': 600,
    'v2_native_provider.command_startup_mode': 2,
    'v2_native_provider.command_ready_seconds': 120,
    'v2_native_provider.preflight_attempts': 5,
    'v2_native_provider.preflight_retry_delay': 30,
    'v2_real_publish.retry_after_max_sec': 300,
    "v2_confinement.memory": 8589934592,
    "v2_confinement.max_memory": 8589934592,
    "v2_confinement.pids": 512,
    "v2_confinement.max_pids": 512,
    "v2_confinement.cpus": 8,
    "v2_confinement.max_cpus": 8,
    "v2_confinement.fsize": 134217728,
    "v2_confinement.max_fsize": 134217728,
    "v2_confinement.nofile": 8192,
    "v2_confinement.home_tmp_bytes": 1073741824,
    "v2_confinement.tmp_bytes": 1073741824,
    "v2_budget.max_calls": 10000,
    "v2_budget.max_seconds": 86400,
    "v2_budget.max_fallback_models": 5,
    "v2_output_guard.max_archive": 83886080,
    "v2_output_guard.max_total": 67108864,
    "v2_output_guard.max_file": 16777216,
    "v2_output_guard.max_entries": 20000,
    'v2_real_publish.http_attempts': 10,
    'v2_real_publish.retry_delay': 60,
}


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-operational-limit")
        result[key] = value
    return result


def _legacy_policy() -> str:
    return (os.environ.get("V2_LEGACY_CONFIG") or "accept").strip()


def migrate_legacy_keys(row: dict, *, policy: str | None = None) -> dict:
    """Translate former ``v3_*`` keys; the operator's source is never rewritten.

    Kept here, without imports, because agent images copy this file alone.
    Same rule as ``v2_legacy_names``: accept with a warning (default), reject
    with ``V2_LEGACY_CONFIG=reject``, always refuse two different values.
    """
    if policy is None:
        policy = _legacy_policy()
    result = {key: value for key, value in row.items() if not key.startswith("v3_")}
    for key, value in row.items():
        if not key.startswith("v3_"):
            continue
        current = "v2_ext_" + key[len("v3_"):]
        if current in result:
            if type(result[current]) is not type(value) or result[current] != value:
                raise ValueError("legacy-setting-conflict")
            continue
        if policy not in ("accept", "reject"):
            raise ValueError("invalid-v2-legacy-config")
        if policy == "reject":
            raise ValueError("legacy-setting-rejected")
        if key not in _WARNED:
            _WARNED.add(key)
            print(f"V2 | limite ancienne lue : {key} ; renommez-la en {current}",
                  file=sys.stderr, flush=True)
        result[current] = value
    return result


def parse(raw: str) -> dict[str, int | float]:
    # An identical JSON string must be revalidated when the operator changes
    # the migration policy, even within the same long-lived process.
    return _parse(raw, _legacy_policy())


@lru_cache(maxsize=8)
def _parse(raw: str, policy: str) -> dict[str, int | float]:
    try:
        row = json.loads(raw or "{}", object_pairs_hook=_object)
    except (ValueError, TypeError):
        raise ValueError("invalid-operational-limits-json") from None
    if isinstance(row, dict):
        row = migrate_legacy_keys(row, policy=policy)
    if not isinstance(row, dict) or set(row) - DEFAULTS.keys():
        raise ValueError("unknown-operational-limit")
    for key, value in row.items():
        default = DEFAULTS[key]
        if (type(value) is not type(default) or value <= 0
                or value > 2**53 - 1 or not math.isfinite(value)):
            raise ValueError("invalid-operational-limit")
        if key in ABSOLUTE_CEILINGS and value > ABSOLUTE_CEILINGS[key]:
            raise ValueError("absolute-operational-limit")
    return row


def overrides() -> dict[str, int | float]:
    return dict(parse(os.environ.get("OPENCODE_LIMITS_JSON", "")))


def setting(name: str, default: N) -> N:
    if DEFAULTS.get(name) != default:
        raise RuntimeError("operational-limit-registry-drift")
    value = overrides().get(name, default)
    return type(default)(value)


def validate() -> dict[str, int | float]:
    row = DEFAULTS | overrides()
    for key in ("memory", "pids", "cpus", "fsize"):
        if row["v2_confinement." + key] > row["v2_confinement.max_" + key]:
            raise ValueError("inconsistent-container-limits")
    if row["v2_output_guard.max_file"] > row["v2_output_guard.max_total"] or row["v2_output_guard.max_total"] > row["v2_output_guard.max_archive"]:
        raise ValueError("inconsistent-archive-limits")
    return row


if __name__ == "__main__":
    validate()
    print("Operational limits: valid")
