"""Opt-in central configuration for isolated V2.15–V2.29 modules.

No dispatch, credential reading, network, runner activation or publication.
Existing direct APIs and their defaults remain available unchanged.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting
from scripts import (
    v2_ext_architecture as arch,
)
from scripts import (
    v2_ext_architecture_advanced as advanced,
)
from scripts import (
    v2_ext_backup as backup,
)
from scripts import (
    v2_ext_dashboard_auto as dashboard,
)
from scripts import (
    v2_ext_dependencies as dep,
)
from scripts import (
    v2_ext_dependencies_live as live,
)
from scripts import (
    v2_ext_independent_audit as audit,
)
from scripts import (
    v2_ext_measurement as measurement,
)
from scripts import (
    v2_ext_performance as perf,
)
from scripts import (
    v2_ext_provider_health as health,
)
from scripts import (
    v2_ext_qualification_final as qualification,
)
from scripts import (
    v2_ext_recovered_lots as recovered,
)
from scripts import (
    v2_ext_selection as selection,
)
from scripts import (
    v2_ext_telegram as telegram,
)
from scripts import (
    v2_ext_telegram_control as control,
)

MAX_BYTES = 1024 * 1024  # configuration envelope safety ceiling


def _limits(rows: tuple[tuple[Any, int], ...]) -> None:
    if any(
        type(value) is not int or not 1 <= value <= ceiling for value, ceiling in rows
    ):
        raise ValueError("invalid legacy limit")


@dataclass(frozen=True)
class Performance:
    enabled: bool = False
    models: tuple[str, ...] = perf.MODELS
    days: int = 7
    min_sample: int = perf.MIN_SAMPLE
    max_events: int = perf.MAX_EVENTS
    max_bytes: int = perf.MAX_BYTES

    def __post_init__(self) -> None:
        _limits(((self.max_bytes, perf.MAX_BYTES),))
        perf.summarize(
            {"schema": "v3-performance-events/1", "events": []},
            now=1,
            models=self.models,
            days=self.days,
            min_sample=self.min_sample,
            max_events=self.max_events,
        )


@dataclass(frozen=True)
class Architecture:
    enabled: bool = False
    max_files: int = arch.DEFAULT_MAX_FILES
    max_source_bytes: int = arch.DEFAULT_MAX_SOURCE_BYTES
    typescript_module: str | None = None
    max_entries: int = arch.MAX_ENTRIES
    max_total_bytes: int = arch.MAX_TOTAL_SOURCE_BYTES
    timeout_seconds: int = 30
    hotspot_limit: int = 20

    def __post_init__(self) -> None:
        _limits(
            (
                (self.max_files, arch.DEFAULT_MAX_FILES),
                (self.max_source_bytes, arch.DEFAULT_MAX_SOURCE_BYTES),
                (self.max_entries, arch.MAX_ENTRIES),
                (self.max_total_bytes, arch.MAX_TOTAL_SOURCE_BYTES),
                (self.timeout_seconds, setting("v2_ext_central_config.architecture_timeout_ceiling", 120)),
                (self.hotspot_limit, arch.DEFAULT_MAX_FILES),
            )
        )
        if self.typescript_module is not None and (
            type(self.typescript_module) is not str
            or not Path(self.typescript_module).is_absolute()
        ):
            raise ValueError("absolute trusted compiler required")


@dataclass(frozen=True)
class Dependencies:
    enabled: bool = False
    max_file_bytes: int = dep.MAX_FILE
    max_entries: int = dep.MAX_ENTRIES
    max_files: int = dep.MAX_FILES
    max_total_bytes: int = dep.MAX_TOTAL
    max_rows: int = dep.MAX_ROWS

    def __post_init__(self) -> None:
        _limits(
            (
                (self.max_file_bytes, dep.MAX_FILE),
                (self.max_entries, dep.MAX_ENTRIES),
                (self.max_files, dep.MAX_FILES),
                (self.max_total_bytes, dep.MAX_TOTAL),
                (self.max_rows, dep.MAX_ROWS),
            )
        )


_TYPES = {
    "telegram": telegram.Config,
    "performance": Performance,
    "architecture": Architecture,
    "dependencies": Dependencies,
    "measurement": measurement.Config,
    "selection": selection.Config,
    "telegram_control": control.Config,
    "dashboard_auto": dashboard.Config,
    "dependencies_live": live.Config,
    "architecture_advanced": advanced.Config,
    "provider_health": health.Config,
    "independent_audit": audit.Config,
    "backup": backup.Config,
    "qualification_final": qualification.Config,
    "recovered": recovered.Config,
}
NAMES = tuple(_TYPES)
_MODEL_MODULES = ("measurement", "selection", "dashboard_auto", "performance")


def _json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _native(name: str, settings: dict[str, Any], models: tuple[str, ...]) -> Any:
    cls = _TYPES[name]
    if not isinstance(settings, dict) or set(settings) - {f.name for f in fields(cls)}:
        raise ValueError("unknown module setting")
    data = dict(settings)
    if name in _MODEL_MODULES:
        if "models" in data:
            raise ValueError("models must be declared centrally")
        data["models"] = models
    if "enabled" in data and type(data["enabled"]) is not bool:
        raise ValueError("invalid module switch")
    if name == "telegram_control":
        return control.config_from_mapping(data)
    if hasattr(cls, "from_mapping"):
        return cls.from_mapping(data)
    return cls(**data)


@dataclass(frozen=True)
class Central:
    canonical: bytes
    enabled: bool
    models: tuple[str, ...]
    active_model: str | None

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.canonical).hexdigest()

    def module(self, name: str) -> Any:
        if name not in _TYPES:
            raise ValueError("unknown module")
        # Reconstruct validated objects; mutable native fields cannot change the snapshot.
        return _native(
            name, json.loads(self.canonical)["modules"].get(name, {}), self.models
        )

    def performance(self, document: Any, *, now: int) -> dict[str, Any] | None:
        cfg = self.module("performance")
        if not self.enabled or not cfg.enabled:
            return None
        if isinstance(document, bytes):
            document = perf.parse_input(document, max_bytes=cfg.max_bytes)
        return perf.summarize(
            document,
            now=now,
            days=cfg.days,
            models=cfg.models,
            min_sample=cfg.min_sample,
            max_events=cfg.max_events,
        )

    def architecture(self, root: Path) -> dict[str, Any] | None:
        cfg = self.module("architecture")
        if not self.enabled or not cfg.enabled:
            return None
        kw = asdict(cfg)
        del kw["enabled"]
        if kw["typescript_module"] is not None:
            kw["typescript_module"] = Path(kw["typescript_module"])
        return arch.analyze(root, **kw)

    def dependencies(
        self, root: Path, snapshot: Path | None = None
    ) -> dict[str, Any] | None:
        cfg = self.module("dependencies")
        if not self.enabled or not cfg.enabled:
            return None
        kw = asdict(cfg)
        del kw["enabled"]
        return dep.scan(root, snapshot, **kw)


def parse(raw: bytes) -> Central:
    """Strict JSON and cross-module policy validation, with no side effects."""
    if type(raw) is not bytes or len(raw) > MAX_BYTES:
        raise ValueError("configuration size")
    data = perf.parse_input(raw, max_bytes=MAX_BYTES)
    if not isinstance(data, dict) or set(data) - {
        "schema",
        "enabled",
        "models",
        "active_model",
        "modules",
    }:
        raise ValueError("invalid central configuration")
    if data.get("schema", "v3-central-config/1") != "v3-central-config/1":
        raise ValueError("invalid schema")
    enabled = data.get("enabled", False)
    models = data.get("models", list(perf.MODELS))
    active = data.get("active_model")
    modules = data.get("modules", {})
    if (
        type(enabled) is not bool
        or not isinstance(models, list)
        or not models
        or any(type(m) is not str or m not in perf.MODELS for m in models)
        or len(set(models)) != len(models)
        or (active is not None and (type(active) is not str or active not in models))
        or not isinstance(modules, dict)
        or set(modules) - set(NAMES)
    ):
        raise ValueError("invalid central policy")
    validated = {
        name: _native(name, modules.get(name, {}), tuple(models)) for name in NAMES
    }
    if not enabled and any(cfg.enabled for cfg in validated.values()):
        raise ValueError("central switch disabled")
    m, s, h, d = (
        validated[n]
        for n in ("measurement", "selection", "provider_health", "dashboard_auto")
    )
    if s.enabled and active is None:
        raise ValueError("single active model required")
    if h.enabled and (not s.enabled or h.source != s.source):
        raise ValueError("health requires matching selection policy")
    if m.enabled and (
        (s.enabled and m.source != s.source)
        or (d.enabled and m.source not in d.sources)
    ):
        raise ValueError("incompatible measurement provenance")
    r = validated["recovered"]
    if r.selection and (not s.enabled or s.source != "local_observed"):
        raise ValueError("recovered selection requires observed central selection")
    if r.audit and (
        not validated["independent_audit"].enabled
        or validated["independent_audit"].allow_dispatch
    ):
        raise ValueError(
            "recovered audit requires a pinned non-dispatching primary reviewer"
        )
    if validated["telegram"].enabled and validated["telegram_control"].enabled:
        raise ValueError("two Telegram consumers forbidden")
    effective = {}
    for name, cfg in validated.items():
        # Default extension is omitted to preserve the original C2 canonical hash.
        if name == "recovered" and cfg == recovered.Config():
            continue
        row = asdict(cfg)
        if name in _MODEL_MODULES:
            del row["models"]
        effective[name] = row
    canonical = _json(
        {
            "schema": "v3-central-config/1",
            "enabled": enabled,
            "models": models,
            "active_model": active,
            "modules": effective,
        }
    )
    if len(canonical) > MAX_BYTES:
        raise ValueError("effective configuration too large")
    return Central(canonical, enabled, tuple(models), active)


def load(path: Path) -> Central:
    with path.open("rb") as stream:
        return parse(stream.read(MAX_BYTES + 1))


def example() -> bytes:
    data = json.loads(parse(b"{}").canonical)
    data["modules"]["recovered"] = asdict(recovered.Config())
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()
