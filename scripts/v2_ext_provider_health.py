"""Passive model-path health and one-shot failover intent. No dispatch or network."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from threading import Lock
from typing import Any

from scripts import v2_ext_performance as perf
from scripts import v2_ext_selection as selection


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
    source: str = "local_observed"
    window_seconds: int = 900
    max_age_seconds: int = 300
    min_evaluated: int = 20
    failure_threshold_bps: int = 5000
    healthy_max_failure_bps: int = 1000
    cooldown_seconds: int = 600
    approval_ttl_seconds: int = 120

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or self.source not in (
            "local_observed",
            "synthetic",
        ):
            raise ValueError("invalid health configuration")
        for value, low, high in (
            (self.window_seconds, 1, 90 * perf.DAY),
            (self.max_age_seconds, 1, 90 * perf.DAY),
            (self.min_evaluated, 1, perf.MAX_EVENTS),
            (self.failure_threshold_bps, 1, 10000),
            (self.healthy_max_failure_bps, 0, 9999),
            (self.cooldown_seconds, 0, 90 * perf.DAY),
            (self.approval_ttl_seconds, 1, perf.DAY),
        ):
            if not _int(value, low, high):
                raise ValueError("invalid health limit")
        if (
            self.max_age_seconds > self.window_seconds
            or self.healthy_max_failure_bps >= self.failure_threshold_bps
        ):
            raise ValueError("inconsistent health limits")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("invalid health configuration fields")
        return cls(**dict(data))


def preview(
    config: Config,
    selector: selection.Config,
    *,
    active_model: str,
    revision: str,
    last_switch_at: int | None,
    coverage_complete: bool,
    document: Any,
    quotas: Any,
    now: int,
) -> dict[str, Any]:
    """Evaluate a trusted adapter snapshot; neither freshness nor coverage is provider proof."""
    if (
        not isinstance(config, Config)
        or not isinstance(selector, selection.Config)
        or active_model not in perf.MODELS
        or not isinstance(revision, str)
        or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", revision) is None
        or type(coverage_complete) is not bool
        or not _int(now, 1, selection.MAX_TIME)
        or (last_switch_at is not None and not _int(last_switch_at, 1, now))
    ):
        raise ValueError("invalid health context")
    result: dict[str, Any] = {
        "schema": "v3-provider-health/1",
        "active_model": active_model,
        "revision": revision,
        "recommended_model": None,
        "approval_required": False,
        "health": {},
        "source": config.source,
        "simulation_only": config.source == "synthetic",
        "coverage_complete": coverage_complete,
        "provider_independently_verified": False,
        "launch_authorized": False,
        "production_ready": False,
    }
    if not config.enabled:
        result["status"] = "disabled"
        return result
    # Reuse complete validation, including duplicate IDs and future timestamps.
    perf.summarize(document, now=now)
    rows = document["events"]
    for model in dict.fromkeys((active_model, *selector.models)):
        evaluated = [
            row
            for row in rows
            if row["model"] == model
            and row["source"] == config.source
            and row["observed_at"] > now - config.window_seconds
            and row["outcome"] != "cancelled"
        ]
        failures = sum(row["outcome"] in ("failure", "timeout") for row in evaluated)
        n = len(evaluated)
        newest = max((row["observed_at"] for row in evaluated), default=None)
        state = "unknown"
        if (
            coverage_complete
            and n >= config.min_evaluated
            and newest is not None
            and now - newest <= config.max_age_seconds
        ):
            if failures * 10000 >= config.failure_threshold_bps * n:
                state = "unhealthy"
            elif failures * 10000 <= config.healthy_max_failure_bps * n:
                state = "healthy"
            else:
                state = "degraded"
        result["health"][model] = {
            "state": state,
            "evaluated": n,
            "failures": failures,
            "failure_rate_bps": failures * 10000 // n if n else None,
            "latest_evaluated_at": newest,
        }
    current = result["health"][active_model]["state"]
    if not coverage_complete:
        result["status"] = "coverage_incomplete"
    elif current == "unknown":
        result["status"] = "active_unknown"
    elif current != "unhealthy":
        result["status"] = "keep"
    elif last_switch_at is not None and now - last_switch_at < config.cooldown_seconds:
        result["status"] = "cooldown"
    elif (
        not selector.enabled
        or not selector.require_quota
        or selector.source != config.source
    ):
        result["status"] = "selection_unavailable"
    else:
        candidates = tuple(
            m
            for m in selector.models
            if m != active_model and result["health"][m]["state"] == "healthy"
        )
        if candidates:
            proposed = selection.preview(
                replace(selector, models=candidates),
                active_model=active_model,
                document=document,
                quotas=quotas,
                now=now,
            )
            result["recommended_model"] = proposed["recommended_model"]
            result["selection_excluded"] = proposed["excluded"]
        if result["recommended_model"] is None:
            result["status"] = "no_eligible_candidate"
        elif config.source == "synthetic":
            result["status"] = "simulation"
        else:
            result["status"] = "approval_required"
            result["approval_required"] = True
            # Exact snapshot plus state revision. A changed input requires a new approval.
            result["snapshot_sha256"] = _digest(
                {
                    "events": document,
                    "quotas": quotas,
                    "revision": revision,
                    "active_model": active_model,
                    "last_switch_at": last_switch_at,
                    "coverage_complete": coverage_complete,
                }
            )
    return result


class Controller:
    """In-memory one-shot approvals; trusted caller authenticates the operator.

    The runner must atomically compare the expected revision, enforce its own
    launch/cost policy and apply a single active-model change. This controller
    deliberately never activates a model, retries a request or authorizes a launch.
    """

    def __init__(self, config: Config, selector: selection.Config) -> None:
        if not isinstance(config, Config) or not isinstance(selector, selection.Config):
            raise ValueError("validated configuration required")
        self._config = config
        self._selector = selector
        self._lock = Lock()
        self._pending: tuple[str, int, str, str] | None = None

    def request(self, **context: Any) -> dict[str, Any]:
        with self._lock:
            self._pending = None
            result = preview(self._config, self._selector, **context)
            if result["approval_required"]:
                token = secrets.token_urlsafe(24)
                self._pending = (
                    _digest(token),
                    context["now"],
                    result["snapshot_sha256"],
                    result["recommended_model"],
                )
                result["approval_token"] = token
                result["expires_at"] = (
                    context["now"] + self._config.approval_ttl_seconds
                )
            return result

    def cancel(self) -> None:
        with self._lock:
            self._pending = None

    def confirm(self, token: str, **context: Any) -> dict[str, Any]:
        with self._lock:
            pending = self._pending
            if (
                pending is None
                or not isinstance(token, str)
                or len(token) > 128
                or not hmac.compare_digest(pending[0], _digest(token))
            ):
                raise ValueError("no matching pending approval")
            # Consume even if revalidation fails. Never retry an old approval.
            self._pending = None
            _, issued, snapshot, target = pending
            now = context.get("now")
            if not _int(now, issued, issued + self._config.approval_ttl_seconds - 1):
                raise ValueError("approval expired or clock reversed")
            result = preview(self._config, self._selector, **context)
            if (
                not result["approval_required"]
                or result["recommended_model"] != target
                or result.get("snapshot_sha256") != snapshot
            ):
                raise ValueError("approval context changed")
            return {
                "schema": "v3-failover-intent/1",
                "previous_model": result["active_model"],
                "selected_model": target,
                "expected_revision": result["revision"],
                "snapshot_sha256": snapshot,
                "requires_atomic_external_activation": True,
                "launch_authorized": False,
                "production_ready": False,
            }
