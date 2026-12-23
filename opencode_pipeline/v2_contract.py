"""Strict structural checks for the *observed* 2.3.0 contract.

This is not a policy evaluator, a run admission gate or a build attestation.
The capture is incomplete; unproved provider/model isolation is a refusal.
"""
from __future__ import annotations

import copy
import json
from pathlib import PurePosixPath
from typing import Any, TypeGuard

from opencode_pipeline.operational_limits import setting

CONTRACT_ID = "opencode-2.3.0/observed-1"
MAX_JSON = setting('v2_contract.max_json', 8 * 1024 * 1024)
BUILTINS: frozenset[str] = frozenset({"build", "plan", "explore", "general", "compaction", "summary", "title"})
AGENT_KEYS: frozenset[str] = frozenset({"id", "name", "description", "mode", "hidden", "permissions", "request", "system", "model", "steps"})
PROVIDER_KEYS: frozenset[str] = frozenset({"activation", "id", "integrationID", "name", "package", "settings"})
REQUEST_EMPTY: dict[str, dict[str, Any]] = {"body": {}, "headers": {}, "settings": {}}


def parse_json(raw: bytes) -> Any:
    if not raw or len(raw) > MAX_JSON:
        raise ValueError("json-size")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in items:
            if key in obj:
                raise ValueError("json-duplicate-key")
            obj[key] = value
        return obj

    def invalid(_: str) -> Any:
        raise ValueError("json-nonfinite")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=invalid)


def source_model(value: str) -> dict[str, str]:
    provider, model = value.split("/")
    if not provider or not model:
        raise ValueError("invalid-model")
    return {"providerID": provider, "model": model}


def normalized_inline(expected: dict[str, Any]) -> dict[str, Any]:
    """Normalize only model fields for which there is actual capture evidence."""
    result: dict[str, Any] = copy.deepcopy(expected)
    for key in ("model", "small_model"):
        if key in result:
            result[key] = source_model(result[key])
    for agent in result["agents"].values():
        if "model" in agent:
            agent["model"] = source_model(agent["model"])
    return result


def agent_model(value: str | None) -> dict[str, str] | None:
    if value is None:
        return None
    model = source_model(value)
    return {"providerID": model["providerID"], "id": model["model"]}


def exact(left: Any, right: Any) -> bool:
    """JSON equality without Python's bool == int ambiguity."""
    return json.dumps(left, sort_keys=True, separators=(",", ":"), allow_nan=False) == json.dumps(
        right, sort_keys=True, separators=(",", ":"), allow_nan=False)


def valid_rules(value: Any) -> TypeGuard[list[dict[str, str]]]:
    return isinstance(value, list) and all(
        isinstance(rule, dict) and set(rule) == {"action", "resource", "effect"}
        and all(isinstance(rule[k], str) and bool(rule[k]) for k in rule)
        and rule["effect"] in ("allow", "deny", "ask") for rule in value)


def ordered_rules(rules: list[dict[str, str]], block: list[dict[str, str]]) -> bool:
    starts = [i for i in range(len(rules) - len(block) + 1)
              if exact(rules[i:i + len(block)], block)]
    return len(starts) == 1 and all(r["effect"] == "deny" for r in rules[starts[0] + len(block):])


def indexed(rows: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(rows, list):
        raise ValueError("records-not-list")
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"] or row["id"] in result:
            raise ValueError("invalid-or-duplicate-id")
        result[row["id"]] = row
    return result


def inspect(sources: Any, agents: Any, providers: Any, expected: dict[str, Any], *,
            allowed_paths: frozenset[str], required_paths: frozenset[str] = frozenset()) -> dict[str, Any]:
    findings: list[str] = []
    pending: list[str] = []
    # Paths must be canonical and explicitly supplied by a trusted collector.
    # For captured fixtures only, the collector substitutes <run-root>.
    paths: list[str] = []
    inline: list[Any] = []
    if not isinstance(sources, list):
        findings.append("sources-shape")
    else:
        for row in sources:
            if not isinstance(row, dict) or set(row) - {"path", "type", "info"}:
                findings.append("source-shape")
                continue
            if "path" not in row:
                if row.get("type") != "document":
                    findings.append("inline-type")
                inline.append(row.get("info"))
            else:
                path = row["path"]
                if not isinstance(path, str) or path not in allowed_paths or ".." in PurePosixPath(path).parts:
                    findings.append("source-path")
                else:
                    paths.append(path)
                if row.get("type") not in ("directory", "document"):
                    findings.append("source-type")
        if len(paths) != len(set(paths)) or not required_paths.issubset(paths):
            findings.append("source-inventory")
        if len(inline) != 1 or not exact(inline[0], normalized_inline(expected)):
            findings.append("inline-exact")
        if not sources or not isinstance(sources[-1], dict) or "path" in sources[-1]:
            findings.append("inline-order")
    try:
        by_id = indexed(agents)
    except ValueError:
        findings.append("agents-shape")
        by_id = {}
    wanted = expected["agents"]
    if set(by_id) != set(wanted) | BUILTINS:
        findings.append("agent-inventory")
    for name, spec in wanted.items():
        row = by_id.get(name, {})
        if set(row) - AGENT_KEYS:
            findings.append(f"{name}:unknown-field")
        for key in ("mode", "system", "description", "steps"):
            if not exact(row.get(key), spec.get(key)):
                findings.append(f"{name}:{key}")
        if row.get("hidden") is not False or row.get("request") != REQUEST_EMPTY:
            findings.append(f"{name}:visibility-request")
        if not exact(row.get("model"), agent_model(spec.get("model"))):
            findings.append(f"{name}:model")
        rules = row.get("permissions")
        block = spec["permissions"]
        if not valid_rules(rules) or not valid_rules(block):
            findings.append(f"{name}:rules-shape")
        elif not ordered_rules(rules, block):
            findings.append(f"{name}:rules-order")
    for name in sorted(BUILTINS & set(by_id)):
        row = by_id[name]
        if set(row) - AGENT_KEYS or not valid_rules(row.get("permissions")) or row.get("request") != REQUEST_EMPTY:
            findings.append(f"{name}:builtin-shape")
        if row.get("model") is not None:
            findings.append(f"{name}:builtin-model-override")
        if row.get("hidden") is not (name in {"compaction", "summary", "title"}):
            findings.append(f"{name}:builtin-visibility")
    pending.append("auxiliary-agent-routing-unproved")
    provider_rows: dict[str, dict[str, Any]]
    if not isinstance(providers, dict) or set(providers) - {"data", "location"}:
        findings.append("provider-response-shape")
        provider_rows = {}
    else:
        try:
            provider_rows = indexed(providers.get("data"))
        except ValueError:
            findings.append("provider-records-shape")
            provider_rows = {}
    if any(set(row) - PROVIDER_KEYS for row in provider_rows.values()):
        findings.append("provider-unknown-field")
    if "providers" in expected:
        spec = expected["providers"]["pipeline-budget"]
        provider_row = provider_rows.get("pipeline-budget", {})
        if (provider_row.get("activation") != "enabled" or provider_row.get("package") != spec["package"]
                or not exact(provider_row.get("settings"), spec["settings"])):
            findings.append("provider-binding")
        if set(provider_rows) - {"pipeline-budget"}:
            findings.append("provider-extra-unqualified")
        pending.append("effective-provider-model-inventory-unobserved")
    else:
        pending.append("ecc-provider-unqualified")
    return {"schema": "v2-structure/1", "contract_id": CONTRACT_ID,
            "structural_fields_ok": not findings, "findings": sorted(set(findings)),
            "pending": sorted(set(pending)), "policies_effective": "behavioral-only",
            "qualified": False, "production_ready": False}
