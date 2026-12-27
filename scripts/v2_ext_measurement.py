"""Opt-in passive instrumentation of existing, authorized provider dispatches.

No transport, provider credentials, retry, routing or scheduling is implemented here.
A trusted adapter must call observe around a fully evaluated provider attempt.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from threading import Lock
from typing import Any, TypeVar

from scripts.v2_ext_performance import DAY, MAX_EVENTS, MODELS

T = TypeVar("T")
MAX_DURATION_MS = 7 * DAY * 1000  # V2.16 event protocol limit
MAX_COST = 10**12  # V2.16 event protocol limit
MAX_TIMESTAMP = 4_102_444_800  # V2.16 report protocol limit


def _integer(value: object, lo: int, hi: int) -> bool:
    return type(value) is int and lo <= value <= hi


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    models: tuple[str, ...] = MODELS
    max_events: int = MAX_EVENTS
    max_duration_ms: int = MAX_DURATION_MS
    source: str = "synthetic"
    capture_cost: bool = False

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.capture_cost) is not bool:
            raise ValueError("invalid measurement switches")
        if (
            not isinstance(self.models, tuple)
            or not self.models
            or any(not isinstance(m, str) or m not in MODELS for m in self.models)
            or len(set(self.models)) != len(self.models)
        ):
            raise ValueError("invalid measurement model list")
        if not _integer(self.max_events, 1, MAX_EVENTS) or not _integer(
            self.max_duration_ms, 1, MAX_DURATION_MS
        ):
            raise ValueError("invalid measurement limits")
        if self.source not in ("synthetic", "local_observed"):
            raise ValueError("invalid measurement provenance")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {
            "enabled",
            "models",
            "max_events",
            "max_duration_ms",
            "source",
            "capture_cost",
        }:
            raise ValueError("invalid measurement configuration")
        values = dict(data)
        if "models" in values:
            if not isinstance(values["models"], (list, tuple)):
                raise ValueError("invalid measurement model list")
            values["models"] = tuple(values["models"])
        return cls(**values)


class Collector:
    def __init__(
        self,
        config: Config,
        *,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        wall_time: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(config, Config):
            raise ValueError("validated configuration required")
        self._config = config
        self._clock = monotonic_ns
        self._wall = wall_time
        self._lock = Lock()
        self._events: list[dict[str, Any]] = []
        self._dropped = 0

    def _selected(self, model: str) -> bool:
        return self._config.enabled and model in self._config.models

    def _drop(self) -> None:
        with self._lock:
            self._dropped += 1

    def _start(self) -> int | None:
        try:
            tick = self._clock()
            if type(tick) is int and tick >= 0:
                return tick
        except Exception:
            pass
        self._drop()
        return None

    def _finish(
        self,
        model: str,
        start: int | None,
        outcome: str,
        result: T | None = None,
        cost_reader: Callable[[T], int | None] | None = None,
    ) -> None:
        if start is None:
            return
        try:
            end = self._clock()
            if type(end) is not int or end < start:
                raise ValueError("invalid monotonic time")
            duration = (end - start) // 1_000_000
            timestamp = int(self._wall())
            if not _integer(duration, 0, self._config.max_duration_ms) or not _integer(
                timestamp, 1, MAX_TIMESTAMP
            ):
                raise ValueError("measurement outside protocol bounds")
            cost = None
            if (
                outcome == "success"
                and self._config.capture_cost
                and cost_reader is not None
            ):
                try:
                    # Adapter owns this trusted, local metadata reader. No billing proof.
                    value = cost_reader(result)  # type: ignore[arg-type]
                    if _integer(value, 0, MAX_COST):
                        cost = value
                except Exception:
                    pass
            event = {
                "event_sha256": hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
                "model": model,
                "source": self._config.source,
                "observed_at": timestamp,
                "outcome": outcome,
                "duration_ms": duration,
                "cost_usd_micros": cost,
            }
            event["evidence_sha256"] = hashlib.sha256(
                json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            with self._lock:
                if len(self._events) >= self._config.max_events:
                    self._dropped += 1
                else:
                    self._events.append(event)
        except Exception:
            # An ordinary telemetry failure must not turn a provider result into a failure.
            self._drop()

    def observe(
        self,
        model: str,
        call: Callable[[], T],
        *,
        cost_reader: Callable[[T], int | None] | None = None,
    ) -> T:
        if not self._selected(model):
            return call()
        start = self._start()
        try:
            result = call()
        except asyncio.CancelledError:
            self._finish(model, start, "cancelled")
            raise
        except TimeoutError:
            self._finish(model, start, "timeout")
            raise
        except Exception:
            self._finish(model, start, "failure")
            raise
        self._finish(model, start, "success", result, cost_reader)
        return result

    async def observe_async(
        self,
        model: str,
        call: Callable[[], Awaitable[T]],
        *,
        cost_reader: Callable[[T], int | None] | None = None,
    ) -> T:
        if not self._selected(model):
            return await call()
        start = self._start()
        try:
            result = await call()
        except asyncio.CancelledError:
            self._finish(model, start, "cancelled")
            raise
        except TimeoutError:
            self._finish(model, start, "timeout")
            raise
        except Exception:
            self._finish(model, start, "failure")
            raise
        self._finish(model, start, "success", result, cost_reader)
        return result

    def document(self) -> dict[str, Any]:
        """Snapshot compatible with V2.16; no raw input, output or exception text."""
        with self._lock:
            return {
                "schema": "v3-performance-events/1",
                "events": [row.copy() for row in self._events],
            }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self._config.enabled,
                "source": self._config.source,
                "stored": len(self._events),
                "dropped": self._dropped,
                "provider_independently_verified": False,
                "billing_verified": False,
                "production_ready": False,
                "extra_calls_authorized": False,
            }
