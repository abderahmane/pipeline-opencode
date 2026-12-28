"""Opt-in deterministic model recommendation. No dispatch, activation or network."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from fractions import Fraction
from typing import Any

from scripts import v2_ext_performance as perf

PRIORITIES = ("success", "latency", "cost", "quota")
MAX_TIME = 4_102_444_800  # shared V2.16 protocol boundary
MAX_COST = 10**12  # shared V2.16 protocol boundary
MAX_QUOTA = 10**12  # bounded local snapshot protocol


def _int(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    models: tuple[str, ...] = perf.MODELS
    source: str = "local_observed"
    days: int = 7
    min_evaluated: int = 20
    min_successes_for_latency: int = 20
    min_success_bps: int = 9000
    max_p95_ms: int | None = None
    max_mean_cost_usd_micros: int | None = None
    priorities: tuple[str, ...] = ("success", "latency")
    require_quota: bool = True
    min_remaining_requests: int = 1
    quota_max_age_seconds: int = 300
    approval_ttl_seconds: int = 120

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.require_quota) is not bool:
            raise ValueError("invalid selection switches")
        for value, allowed in (
            (self.models, perf.MODELS),
            (self.priorities, PRIORITIES),
        ):
            if (
                not isinstance(value, tuple)
                or not value
                or any(not isinstance(v, str) or v not in allowed for v in value)
                or len(set(value)) != len(value)
            ):
                raise ValueError("invalid selection list")
        if self.source not in ("local_observed", "synthetic"):
            raise ValueError("invalid selection provenance")
        for limit, low, high in (
            (self.days, 1, 90),
            (self.min_evaluated, 1, perf.MAX_EVENTS),
            (self.min_successes_for_latency, 1, perf.MAX_EVENTS),
            (self.min_success_bps, 0, 10000),
            (self.min_remaining_requests, 1, MAX_QUOTA),
            (self.quota_max_age_seconds, 1, 86400),
            (self.approval_ttl_seconds, 1, 86400),
        ):
            if not _int(limit, low, high):
                raise ValueError("invalid selection limit")
        for optional_limit, high in (
            (self.max_p95_ms, 7 * perf.DAY * 1000),
            (self.max_mean_cost_usd_micros, MAX_COST),
        ):
            if optional_limit is not None and not _int(optional_limit, 0, high):
                raise ValueError("invalid optional limit")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("invalid selection configuration")
        values = dict(data)
        for name in ("models", "priorities"):
            if name in values:
                if not isinstance(values[name], (list, tuple)):
                    raise ValueError("invalid selection list")
                values[name] = tuple(values[name])
        return cls(**values)


def _quota_snapshot(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or any(model not in perf.MODELS for model in value):
        raise ValueError("invalid quota snapshot")
    result = {}
    for model, row in value.items():
        if (
            not isinstance(row, dict)
            or set(row) != {"as_of", "remaining_requests"}
            or not _int(row["as_of"], 1, MAX_TIME)
            or not _int(row["remaining_requests"], 0, MAX_QUOTA)
        ):
            raise ValueError("invalid quota entry")
        result[model] = row.copy()
    return result


def _evaluate(
    config: Config,
    active_model: str,
    document: Any,
    quotas: Any,
    now: int,
    *,
    issued_at: int,
) -> dict[str, Any]:
    if (
        not isinstance(config, Config)
        or active_model not in perf.MODELS
        or not _int(now, 1, MAX_TIME)
        or not _int(issued_at, 1, now)
    ):
        raise ValueError("invalid selection context")
    result: dict[str, Any] = {
        "schema": "v3-selection-proposal/1",
        "enabled": config.enabled,
        "active_model": active_model,
        "recommended_model": None,
        "approval_required": False,
        "simulation_only": config.source == "synthetic",
        "launch_authorized": False,
        "production_ready": False,
        "provider_independently_verified": False,
        "quota_independently_verified": False,
        "billing_verified": False,
        "excluded": {},
        "eligible": [],
        "issued_at": issued_at,
        "expires_at": issued_at + config.approval_ttl_seconds,
        "config_sha256": _digest(asdict(config)),
    }
    if not config.enabled:
        result["status"] = "disabled"
        return result
    report = perf.summarize(document, now=now, days=config.days)
    q = _quota_snapshot(quotas)
    result["input_sha256"] = _digest({"events": document, "quotas": q})
    metrics = {
        group["model"]: group["current"]
        for group in report["groups"]
        if group["source"] == config.source
    }
    scored = []
    cost_required = (
        "cost" in config.priorities or config.max_mean_cost_usd_micros is not None
    )
    latency_required = "latency" in config.priorities or config.max_p95_ms is not None
    for index, model in enumerate(config.models):
        reasons = []
        m = metrics.get(model)
        mean = None
        if m is None or m["evaluated"] < config.min_evaluated:
            reasons.append("insufficient_sample")
        if m is not None:
            if (
                not m["evaluated"]
                or m["success"] * 10_000 < config.min_success_bps * m["evaluated"]
            ):
                reasons.append("success_below_threshold")
            if latency_required:
                if (
                    m["success"] < config.min_successes_for_latency
                    or m["successful_latency_p95_ms"] is None
                ):
                    reasons.append("latency_sample_insufficient")
                elif (
                    config.max_p95_ms is not None
                    and m["successful_latency_p95_ms"] > config.max_p95_ms
                ):
                    reasons.append("latency_above_threshold")
            if m["attempts"] and m["total_cost_usd_micros"] is not None:
                mean = Fraction(m["total_cost_usd_micros"], m["attempts"])
            if cost_required:
                if mean is None:
                    reasons.append("cost_unknown")
                elif (
                    config.max_mean_cost_usd_micros is not None
                    and mean > config.max_mean_cost_usd_micros
                ):
                    reasons.append("cost_above_threshold")
        elif cost_required:
            reasons.append("cost_unknown")
        entry = q.get(model)
        quota_required = config.require_quota or "quota" in config.priorities
        if entry is None:
            if quota_required:
                reasons.append("quota_unknown")
        elif not 0 <= now - entry["as_of"] <= config.quota_max_age_seconds:
            reasons.append("quota_stale")
        elif entry["remaining_requests"] < config.min_remaining_requests:
            reasons.append("quota_exhausted")
        if reasons:
            result["excluded"][model] = reasons
            continue
        assert m is not None
        # Exact fractions avoid rounding ties on cost and success.
        values = {
            "success": -Fraction(m["success"], m["evaluated"]),
            "latency": m["successful_latency_p95_ms"],
            "cost": mean,
            "quota": -entry["remaining_requests"] if entry is not None else None,
        }
        rank = tuple(values[name] for name in config.priorities) + (
            model != active_model,
            index,
        )
        details = {
            "model": model,
            "evaluated": m["evaluated"],
            "success": m["success"],
            "success_rate_bps": m["success_rate_bps"],
            "p95_ms": m["successful_latency_p95_ms"],
            "mean_cost_usd_micros": (
                {"numerator": mean.numerator, "denominator": mean.denominator}
                if mean is not None
                else None
            ),
            "remaining_requests": entry["remaining_requests"]
            if entry is not None
            else None,
        }
        scored.append((rank, details))
    scored.sort(key=lambda item: item[0])
    result["eligible"] = [details for _, details in scored]
    if scored:
        selected = scored[0][1]["model"]
        result["recommended_model"] = selected
        result["approval_required"] = (
            selected != active_model and not result["simulation_only"]
        )
        result["status"] = (
            "simulation"
            if result["simulation_only"]
            else ("keep" if selected == active_model else "approval_required")
        )
    else:
        result["status"] = "no_eligible_candidate"
    return result


def preview(
    config: Config, *, active_model: str, document: Any, quotas: Any, now: int
) -> dict[str, Any]:
    result = _evaluate(config, active_model, document, quotas, now, issued_at=now)
    result["proposal_sha256"] = _digest(result)
    return result


def confirm(
    config: Config,
    proposal: dict[str, Any],
    approval_sha256: str,
    *,
    active_model: str,
    document: Any,
    quotas: Any,
    now: int,
) -> dict[str, Any]:
    """Validate explicit approval on fresh inputs. Return intent only, never activate.

    Caller is responsible for authenticated operator, one-time consumption and
    atomic compare-and-set against the true active model before changing it.
    """
    if (
        not isinstance(proposal, dict)
        or not isinstance(approval_sha256, str)
        or perf.SHA.fullmatch(approval_sha256) is None
        or not _int(now, 1, MAX_TIME)
        or not _int(proposal.get("issued_at"), 1, now)
        or not isinstance(config, Config)
        or config.source != "local_observed"
        or not config.enabled
    ):
        raise ValueError("invalid approval context")
    issued = proposal["issued_at"]
    if now >= issued + config.approval_ttl_seconds:
        raise ValueError("approval expired")
    expected = _evaluate(config, active_model, document, quotas, now, issued_at=issued)
    pin = _digest(expected)
    if (
        not hmac.compare_digest(pin, approval_sha256)
        or _digest(proposal) != _digest({**expected, "proposal_sha256": pin})
        or not expected["approval_required"]
    ):
        raise ValueError("approval does not match current proposal")
    return {
        "schema": "v3-selection-intent/1",
        "previous_model": active_model,
        "selected_model": expected["recommended_model"],
        "proposal_sha256": pin,
        "requires_external_activation": True,
        "launch_authorized": False,
        "production_ready": False,
    }
