"""Opt-in local report refresh for V2.20 snapshots. POSIX, trusted private workspace."""

from __future__ import annotations

import fcntl
import json
import math
import os
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, cast

from scripts import v2_ext_performance as p


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    interval_seconds: int = 60
    days: int = 7
    retention_days: int = 30
    max_events: int = p.MAX_EVENTS
    format: str = "json"
    sources: tuple[str, ...] = tuple(p.SOURCES)
    min_sample: int = p.MIN_SAMPLE
    models: tuple[str, ...] = p.MODELS

    def __post_init__(self) -> None:
        p.summarize(
            {"schema": "v3-performance-events/1", "events": []},
            now=1,
            models=self.models,
            min_sample=self.min_sample,
        )
        if (
            type(self.enabled) is not bool
            or not p._bounded(self.interval_seconds, 1, 86400)
            or not p._bounded(self.days, 1, 90)
            or not p._bounded(self.retention_days, 2 * self.days, 365)
            or not p._bounded(self.max_events, 1, p.MAX_EVENTS)
            or self.format not in ("json", "html")
            or not isinstance(self.sources, tuple)
            or not self.sources
            or any(not isinstance(s, str) or s not in p.SOURCES for s in self.sources)
            or len(set(self.sources)) != len(self.sources)
        ):
            raise ValueError("invalid dashboard configuration")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {
            "enabled",
            "interval_seconds",
            "days",
            "retention_days",
            "max_events",
            "format",
            "sources",
            "min_sample",
            "models",
        }:
            raise ValueError("invalid dashboard configuration")
        values = dict(data)
        for name in ("sources", "models"):
            if name in values:
                if not isinstance(values[name], (list, tuple)):
                    raise ValueError("invalid configuration list")
                values[name] = tuple(values[name])
        return cls(**values)


def _private_file(path: Path) -> bool:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or st.st_mode & 0o077
        or st.st_nlink != 1
    ):
        raise ValueError("unsafe dashboard file")
    return True


def _atomic(path: Path, raw: bytes) -> None:
    _private_file(path)
    fd, name = tempfile.mkstemp(prefix=".dashboard-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        Path(name).unlink(missing_ok=True)


def _json(document: Any) -> bytes:
    return (
        json.dumps(document, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        + "\n"
    ).encode()


def _validate(document: Any, now: int, cfg: Config) -> list[dict[str, Any]]:
    # Reuse the existing protocol validation including duplicate IDs and bounds.
    p.summarize(
        document, now=now, days=cfg.days, models=cfg.models, min_sample=cfg.min_sample
    )
    return cast(list[dict[str, Any]], document["events"])


class Dashboard:
    def __init__(
        self,
        config: Config,
        root: Path,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if not isinstance(config, Config):
            raise ValueError("validated dashboard config required")
        self.config = config
        self.root = Path(root).absolute()
        self._mono = monotonic
        self._wall = wall
        self._last: float | None = None
        self._thread_lock = Lock()

    def _prepare(self) -> None:
        # Parent must already exist and be trusted by the operator.
        if self.root.resolve() != self.root:
            raise ValueError("symlink dashboard path")
        self.root.mkdir(mode=0o700, exist_ok=True)
        st = self.root.lstat()
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
        ):
            raise ValueError("unsafe dashboard directory")

    def refresh(self, snapshot: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Call from an existing runner tick. No background thread or provider calls."""
        if not self.config.enabled:
            return {"status": "disabled"}
        with self._thread_lock:
            tick = self._mono()
            if not math.isfinite(tick) or (
                self._last is not None and tick < self._last
            ):
                raise ValueError("invalid monotonic clock")
            if (
                self._last is not None
                and tick - self._last < self.config.interval_seconds
            ):
                return {"status": "not_due"}
            self._prepare()
            lock_path = self.root / ".lock"
            _private_file(lock_path)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                result = self._publish(snapshot)
            finally:
                os.close(fd)
            self._last = tick
            return result

    def _publish(self, snapshot: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        cfg = self.config
        history = self.root / "history.json"
        latest = self.root / f"latest.{cfg.format}"
        _private_file(latest)
        # Snapshot before wall clock so a just-finished attempt is not in the future.
        incoming = snapshot()
        now = int(self._wall())
        rows = _validate(incoming, now, cfg)
        old = []
        if _private_file(history):
            with history.open("rb") as stream:
                old = _validate(p.parse_input(stream.read(p.MAX_BYTES + 1)), now, cfg)
        cutoff = now - cfg.retention_days * p.DAY
        merged: dict[str, dict[str, Any]] = {}
        expired = 0
        for row in old + rows:
            if row["observed_at"] <= cutoff:
                expired += 1
                continue
            key = row["event_sha256"]
            if key in merged and merged[key] != row:
                raise ValueError("conflicting event identity")
            merged[key] = row
        if len(merged) > cfg.max_events:
            raise ValueError("dashboard capacity exceeded; history unchanged")
        retained = sorted(
            merged.values(), key=lambda row: (row["observed_at"], row["event_sha256"])
        )
        document = {"schema": "v3-performance-events/1", "events": retained}
        raw = _json(document)
        if len(raw) > p.MAX_BYTES:
            raise ValueError("dashboard history too large")
        report = p.summarize(
            {
                "schema": document["schema"],
                "events": [r for r in retained if r["source"] in cfg.sources],
            },
            now=now,
            days=cfg.days,
            models=cfg.models,
            min_sample=cfg.min_sample,
        )
        report["refresh"] = {
            "retained_events": len(retained),
            "expired_rows": expired,
            "retention_days": cfg.retention_days,
            "selected_sources": list(cfg.sources),
            "coverage_complete": False,
            "collector_drops_verified": False,
        }
        if cfg.format == "json":
            rendered = _json(report)
        else:
            rendered = (
                p.render_html(report)
                .replace(
                    "</main>",
                    "<p>Historique partiel : couverture et pertes du collecteur non vérifiées.</p></main>",
                )
                .encode()
            )
        # Each file is atomic, not a two-file transaction. History commits first;
        # if publication fails, retry is safe and latest may be older (as_of).
        _atomic(history, raw)
        _atomic(latest, rendered)
        return {
            "status": "published",
            "retained_events": len(retained),
            "reported_events": report["input_events"],
            "as_of": now,
            "coverage_complete": False,
            "production_ready": False,
        }
