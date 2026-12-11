"""Lot 5: phase-scoped native child delegation (offline pilot only)."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from . import agent_permissions as ap
from . import ecc_v2 as ecc
from .v2_budget import ROLES

PARENT = "pipeline-orchestrator"
DEVELOPER = "pipeline-developer"
AUDITOR = "pipeline-auditor"
PROVIDER = "pipeline-budget"
# Deliberately fixed address: a separately isolated trusted gateway, not OmniRoute directly.
BASE_URL = "http://pipeline-budget:8080/v1"
PROBE_PHASES = ("tdd", "code-review")


def native_config(phase: str, env: Mapping[str, str], *, edit_only: bool = False) -> dict[str, Any]:
    if phase not in ecc.PHASES:
        raise ValueError("phase inconnue")
    role, _ = ecc.PHASES[phase]
    if edit_only and phase not in ("build-fix", "review-fix"):
        raise ValueError("phase non autorisée sans shell")
    child = DEVELOPER if role == ecc.WRITER else AUDITOR
    cfg = ecc.profile_config(ecc.EDIT_ONLY if edit_only else role, env)
    # Hard denials for all tools other than the intended single child and
    # normal file tools; no global subagent:* deny followed by accidental allow.
    cfg["policies"] = [p for p in cfg["policies"] if p != {
        "action": "tool.use", "resource": "subagent:*", "effect": "deny"}]
    cfg["policies"] = [
        {"action": "tool.use", "resource": "subagent:*", "effect": "deny"},
        {"action": "tool.use", "resource": f"subagent:{child}", "effect": "allow"},
        ecc._rule("provider.use", "deny"),
        {"action": "provider.use", "resource": PROVIDER, "effect": "allow"},
    ] + cfg["policies"]
    cfg["providers"] = {PROVIDER: {
        "name": "Pipeline budget gateway", "env": ["PIPELINE_V2_GATEWAY_TOKEN"],
        "package": "@opencode/ai/providers/openai-compatible",
        "settings": {"baseURL": BASE_URL, "encoding": "none"},
        "models": {r: {"name": r} for r in ROLES},
    }}
    cfg["model"] = f"{PROVIDER}/orchestrator"
    cfg["experimental"] = {"subagent_depth": 1}
    cfg["default_agent"] = PARENT
    parent_rules = [ecc._rule("*", "deny"), ecc._rule("subagent", "deny"),
                    {"action": "subagent", "resource": child, "effect": "allow"}]
    parent_rules += ap.v2_required_permissions(env)
    agents = {PARENT: {
        "mode": "primary", "description": "Orchestrateur sans accès fichiers ni shell",
        "model": f"{PROVIDER}/orchestrator", "steps": 6,
        "system": ecc._SYSTEM + f" Délègue exclusivement à {child} la phase {phase}. "
        "Attends son rapport final, ne déclare jamais une revue validée par toi-même. "
        "Ne lance pas une seconde session. Si le rapport est incomplet, signale un échec.",
        "permissions": parent_rules,
    }}
    for identifier, profile, alias, steps in ((DEVELOPER, ecc.WRITER, "developer", 16),
                                                (AUDITOR, ecc.READONLY, "auditor", 10)):
        selected = ecc.EDIT_ONLY if edit_only and profile == ecc.WRITER else profile
        spec = ecc.profile_config(selected, env)["agents"][selected]
        spec.update(mode="subagent", description=f"Sous-agent {alias}",
                    model=f"{PROVIDER}/{alias}", steps=steps)
        agents[identifier] = spec
    cfg["agents"] = agents
    return cfg


def check_native(resolved: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    """Conservative: reject unexpected overrides, including model/provider fields.

    Only used for synthetic preflight; exact 2.3.0 normalization is unverified.
    Agent entries must match exactly; built-ins are not allowed as delegation targets.
    """
    problems = []
    for key in ("default_agent", "model", "experimental"):
        if resolved.get(key) != expected[key]:
            problems.append(f"configuration modifiée: {key}")
    providers = resolved.get("providers")
    if not isinstance(providers, dict) or providers.get(PROVIDER) != expected["providers"][PROVIDER]:
        problems.append("gateway modifié ou absent")
    agents = resolved.get("agents")
    for key, spec in expected["agents"].items():
        if not isinstance(agents, dict) or agents.get(key) != spec:
            problems.append(f"agent modifié: {key}")
    rules = resolved.get("policies")
    wanted = expected["policies"]
    # Exact suffix permits earlier repo policies, but no later override.
    if not isinstance(rules, list) or rules[-len(wanted):] != wanted:
        problems.append("policies natives modifiées")
    return problems


@dataclass(frozen=True)
class NativeRequest:
    phase: str
    child: str
    argv: tuple[str, ...]
    config: dict[str, Any]


def prepare_native(phase: str, prompt: str, env: Mapping[str, str], *,
                   staged_diff: str | None = None, edit_only: bool = False) -> NativeRequest:
    # Preserve the lot 4 phase contracts and data limits, without executing CLI.
    prepared = ecc.prepare_request(phase, f"{PROVIDER}/orchestrator", prompt, env,
                                   staged_diff=staged_diff, edit_only=edit_only)
    cfg = native_config(phase, env, edit_only=edit_only)
    child = DEVELOPER if prepared.role in (ecc.WRITER, ecc.EDIT_ONLY) else AUDITOR
    msg = f"Transmets cette mission uniquement à {child}. Attends la fin de la session enfant.\n" + prepared.argv[-1]
    return NativeRequest(phase, child, ("opencode", "run", "--standalone", "--agent", PARENT,
                         "--model", f"{PROVIDER}/orchestrator", "--", msg), cfg)


@dataclass(frozen=True)
class SessionEvidence:
    """Normalized evidence from a FUTURE trusted event collector, not model text."""
    session_id: str
    parent_id: str | None
    agent: str
    state: str
    text: str = ""


def verified_child(request: NativeRequest, root_id: str, sessions: tuple[SessionEvidence, ...], *,
                   exit_code: int, stream_complete: bool) -> str | None:
    """Fail closed if a child is absent, duplicated, still running or failed.

    The collector must guarantee complete authenticated events and quiescence;
    this function cannot establish those from CLI stdout or an AI report.
    """
    if exit_code != 0 or stream_complete is not True or not root_id or len(sessions) != 2:
        return None
    roots = [s for s in sessions if s.session_id == root_id and s.parent_id is None and s.agent == PARENT]
    children = [s for s in sessions if s.session_id != root_id and s.parent_id == root_id and s.agent == request.child]
    if len(roots) != 1 or len(children) != 1 or not children[0].session_id:
        return None
    if any(s.state != "succeeded" for s in sessions) or not children[0].text.strip():
        return None
    return children[0].text
