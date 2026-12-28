"""Opt-in integration boundary for the isolated candidate. No background worker.

Trusted runner owns authorization, transport authentication and atomic state changes.
This facade is not an authentication service or production admission mechanism.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any, TypeVar

from scripts import (
    v2_ext_architecture_advanced as advanced,
)
from scripts import (
    v2_ext_backup as backup,
)
from scripts import (
    v2_ext_central_config as central,
)
from scripts import (
    v2_ext_dashboard_auto as dashboard,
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
    v2_ext_telegram_control as telegram,
)

T = TypeVar("T")
# Legacy Telegram remains a separate interface; never start two consumers.
OPERATIONS = frozenset(central.NAMES) - {"telegram"}


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    operations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.operations) is not tuple
            or any(type(n) is not str or n not in OPERATIONS for n in self.operations)
            or len(set(self.operations)) != len(self.operations)
            or (not self.enabled and self.operations)
        ):
            raise ValueError("invalid orchestrator policy")

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> Config:
        if not isinstance(value, dict) or set(value) - {"enabled", "operations"}:
            raise ValueError("invalid orchestrator settings")
        data = dict(value)
        if "operations" in data:
            if not isinstance(data["operations"], list):
                raise ValueError("operations must be a list")
            data["operations"] = tuple(data["operations"])
        return cls(**data)


class Orchestrator:
    def __init__(
        self,
        config: central.Central,
        policy: Config,
        *,
        dashboard_root: Path | None = None,
        telegram_backend: telegram.Backend | None = None,
        telegram_started: int | None = None,
        backup_source: Path | None = None,
        backup_store: Path | None = None,
        recovered_memory_root: Path | None = None,
    ):
        if (
            not isinstance(config, central.Central)
            or central.parse(config.canonical) != config
            or not isinstance(policy, Config)
        ):
            raise ValueError("validated configuration required")
        ops = frozenset(policy.operations)
        if policy.enabled and not config.enabled:
            raise ValueError("central switch disabled")
        if any(not config.module(n).enabled for n in ops):
            raise ValueError("operation requires enabled module")
        rc = config.module("recovered")
        if "recovered" in ops and (
            (rc.selection and "selection" not in ops)
            or (rc.audit and "independent_audit" in ops)
            or (rc.memory and recovered_memory_root is None)
        ):
            raise ValueError("missing or conflicting recovered integration dependency")
        if (
            "measurement" in ops
            and config.active_model is None
            or "dashboard_auto" in ops
            and ("measurement" not in ops or dashboard_root is None)
            or "provider_health" in ops
            and "selection" not in ops
            or "telegram_control" in ops
            and (telegram_backend is None or telegram_started is None)
            or "backup" in ops
            and (backup_source is None or backup_store is None)
        ):
            raise ValueError("missing required integration dependency")
        self._config = config
        self._policy = policy
        self._ops = ops
        self._recovered_memory_root = recovered_memory_root
        self._collector = (
            measurement.Collector(config.module("measurement"))
            if "measurement" in ops
            else None
        )
        self._dashboard: dashboard.Dashboard | None = None
        if "dashboard_auto" in ops:
            assert dashboard_root is not None  # validated above
            self._dashboard = dashboard.Dashboard(
                config.module("dashboard_auto"), dashboard_root
            )
        self._telegram: telegram.Controller | None = None
        if "telegram_control" in ops:
            assert telegram_backend is not None and telegram_started is not None
            self._telegram = telegram.Controller(
                config.module("telegram_control"),
                telegram_backend,
                started=telegram_started,
            )
        self._telegram_lock = Lock()
        self._backup: backup.Backup | None = None
        if "backup" in ops:
            assert backup_source is not None and backup_store is not None
            self._backup = backup.Backup(
                config.module("backup"), backup_source, backup_store
            )
        self._audit = (
            audit.Controller(config.module("independent_audit"))
            if "independent_audit" in ops
            else None
        )

    def _require(self, name: str) -> None:
        if not self._policy.enabled or name not in self._ops:
            raise PermissionError("operation not enabled and allowed")

    @staticmethod
    def _approval(authorized: bool) -> None:
        if authorized is not True:
            raise PermissionError("explicit trusted runner authorization required")

    def status(self) -> dict[str, Any]:
        return {
            "schema": "v3-orchestrator/1",
            "enabled": self._policy.enabled,
            "operations": sorted(self._ops),
            "config_sha256": self._config.digest,
            "active_model": self._config.active_model,
            "measurement": self._collector.status() if self._collector else None,
            "production_ready": False,
            "publication_authorized": False,
            "runner_integration_verified": False,
        }

    def observe_existing(
        self,
        model: str,
        call: Callable[[], T],
        *,
        authorized: bool,
        cost_reader: Callable[[T], int | None] | None = None,
    ) -> T:
        self._require("measurement")
        self._approval(authorized)
        if model != self._config.active_model:
            raise PermissionError("not the configured active model")
        assert self._collector is not None
        return self._collector.observe(model, call, cost_reader=cost_reader)

    async def observe_existing_async(
        self,
        model: str,
        call: Callable[[], Awaitable[T]],
        *,
        authorized: bool,
        cost_reader: Callable[[T], int | None] | None = None,
    ) -> T:
        self._require("measurement")
        self._approval(authorized)
        if model != self._config.active_model:
            raise PermissionError("not the configured active model")
        assert self._collector is not None
        return await self._collector.observe_async(model, call, cost_reader=cost_reader)

    def _document(self, document: Any = None) -> Any:
        if document is not None:
            return document  # trusted runner-provided historical snapshot, not provider proof
        return (
            self._collector.document()
            if self._collector
            else {"schema": "v3-performance-events/1", "events": []}
        )

    def performance(self, *, now: int, document: Any = None) -> Any:
        self._require("performance")
        return self._config.performance(self._document(document), now=now)

    def refresh_dashboard(self) -> dict[str, Any]:
        self._require("dashboard_auto")
        assert self._dashboard is not None and self._collector is not None
        return self._dashboard.refresh(self._collector.document)

    def selection_preview(
        self, *, quotas: Any, now: int, document: Any = None
    ) -> dict[str, Any]:
        self._require("selection")
        active_model = self._config.active_model
        if active_model is None:
            raise ValueError("active model required")
        return selection.preview(
            self._config.module("selection"),
            active_model=active_model,
            document=self._document(document),
            quotas=quotas,
            now=now,
        )

    def health_preview(
        self,
        *,
        quotas: Any,
        now: int,
        revision: str,
        last_switch_at: int | None = None,
        document: Any = None,
        coverage_complete: bool = False,
    ) -> dict[str, Any]:
        self._require("provider_health")
        # Local telemetry cannot demonstrate complete historical coverage. External
        # coverage is an assertion of the trusted caller, not a provider attestation.
        complete = coverage_complete is True and document is not None
        active_model = self._config.active_model
        if active_model is None:
            raise ValueError("active model required")
        return health.preview(
            self._config.module("provider_health"),
            self._config.module("selection"),
            active_model=active_model,
            revision=revision,
            last_switch_at=last_switch_at,
            coverage_complete=complete,
            document=self._document(document),
            quotas=quotas,
            now=now,
        )

    def architecture(self, root: Path) -> Any:
        self._require("architecture")
        return self._config.architecture(root)

    def architecture_advanced(self, root: Path) -> dict[str, Any]:
        self._require("architecture_advanced")
        return advanced.analyze(root, self._config.module("architecture_advanced"))

    def dependencies(self, root: Path, snapshot: Path | None = None) -> Any:
        self._require("dependencies")
        return self._config.dependencies(root, snapshot)

    def dependencies_live(
        self, root: Path, *, transport: live.Transport | None, authorized: bool
    ) -> dict[str, Any]:
        self._require("dependencies_live")
        self._approval(authorized)
        if not callable(transport):
            raise ValueError("explicit transport required")
        return live.scan(
            root, self._config.module("dependencies_live"), transport=transport
        )

    def telegram_update(self, update: Any, *, now: int, authorized: bool) -> str | None:
        self._require("telegram_control")
        self._approval(authorized)
        assert self._telegram is not None
        with self._telegram_lock:
            return self._telegram.handle(update, now=now)

    def telegram_poll_once(
        self,
        api: Any,
        offset: int | None,
        *,
        clock: Callable[[], float],
        authorized: bool,
    ) -> int | None:
        self._require("telegram_control")
        self._approval(authorized)
        assert self._telegram is not None
        with self._telegram_lock:
            return telegram.poll_once(api, self._telegram, offset, clock=clock)

    def telegram_notification(
        self, *, authorized: bool, deliver: Callable[[str], None] | None = None
    ) -> str | None:
        self._require("telegram_control")
        self._approval(authorized)
        assert self._telegram is not None
        with self._telegram_lock:
            return self._telegram.notification(deliver=deliver)

    def backup_tick(
        self, *, now: int, last_success: int | None, quiescent: bool, authorized: bool
    ) -> dict[str, Any]:
        self._require("backup")
        self._approval(authorized)
        assert self._backup is not None
        return self._backup.tick(
            now=now, last_success=last_success, quiescent=quiescent
        )

    def restore(
        self, archive: Path, expected_sha256: str, target: Path, *, authorized: bool
    ) -> dict[str, Any]:
        self._require("backup")
        self._approval(authorized)
        assert self._backup is not None
        return self._backup.restore(archive, expected_sha256, target)

    def audit_prepare(
        self, *, candidate_sha256: str, evidence: dict[str, str], now: int
    ) -> dict[str, Any]:
        self._require("independent_audit")
        assert self._audit is not None
        return self._audit.prepare(
            candidate_sha256=candidate_sha256, evidence=evidence, now=now
        )

    def audit_dispatch(
        self,
        token: str,
        adapter: Callable[[dict[str, Any]], Any],
        *,
        candidate_sha256: str,
        evidence: dict[str, str],
        now: int,
        authorized: bool,
    ) -> Any:
        self._require("independent_audit")
        self._approval(authorized)
        assert self._audit is not None
        return self._audit.dispatch(
            token,
            adapter,
            candidate_sha256=candidate_sha256,
            evidence=evidence,
            now=now,
        )

    def audit_accept(
        self,
        report: dict[str, Any],
        signature_hex: str,
        *,
        candidate_sha256: str,
        evidence: dict[str, str],
        now: int,
    ) -> dict[str, Any]:
        self._require("independent_audit")
        assert self._audit is not None
        return self._audit.accept(
            report,
            signature_hex,
            candidate_sha256=candidate_sha256,
            evidence=evidence,
            now=now,
        )

    def qualify(
        self, root: Path, manifest: dict[str, Any], *, authorized: bool
    ) -> dict[str, Any]:
        # Tests execute code; only a trusted candidate in a trusted environment.
        self._require("qualification_final")
        self._approval(authorized)
        return qualification.run(
            root, manifest, self._config.module("qualification_final")
        )

    def _recovered(self, feature: str, authorized: bool) -> recovered.Config:
        self._require("recovered")
        self._approval(authorized)
        cfg: recovered.Config = self._config.module("recovered")
        if not cfg.enabled or not getattr(cfg, feature):
            raise PermissionError("recovered feature disabled")
        return cfg

    def recovered_diagnose(
        self,
        *,
        provider: str,
        expected_commit: str,
        observed_commit: str,
        job: str,
        step: str,
        log: bytes,
        authorized: bool,
    ) -> dict[str, Any]:
        return recovered.diagnose(
            self._recovered("ci", authorized),
            provider=provider,
            expected_commit=expected_commit,
            observed_commit=observed_commit,
            job=job,
            step=step,
            log=log,
        )

    def recovered_correction(
        self,
        path: str,
        source: bytes,
        diagnosis: dict[str, Any],
        allowed_paths: tuple[str, ...],
        ruff_executable: Path,
        *,
        authorized: bool,
    ) -> dict[str, Any]:
        return recovered.correction_preview(
            self._recovered("autocorrect", authorized),
            path,
            source,
            diagnosis,
            allowed_paths,
            ruff_executable,
        )

    def recovered_catalog(
        self,
        root: Path,
        project_files: tuple[str, ...],
        task: str,
        catalog: list[dict[str, Any]],
        version: str,
        *,
        authorized: bool,
    ) -> dict[str, Any]:
        return recovered.catalog_preview(
            self._recovered("catalog", authorized),
            root,
            project_files,
            task,
            catalog,
            version,
        )

    def recovered_audit_prepare(
        self,
        *,
        candidate_sha256: str,
        evidence: dict[str, str],
        now: int,
        authorized: bool,
        additional_reviewers: tuple[audit.Config, ...] = (),
        approved_extra: bool = False,
        extra_budget: int = 0,
    ) -> recovered.AuditBatch:
        cfg = self._recovered("audit", authorized)
        if not isinstance(additional_reviewers, tuple):
            raise ValueError("explicit additional reviewers required")
        return recovered.AuditBatch(
            cfg,
            [self._config.module("independent_audit"), *additional_reviewers],
            candidate_sha256=candidate_sha256,
            evidence=evidence,
            now=now,
            approved_extra=approved_extra,
            extra_budget=extra_budget,
        )

    def recovered_prepare_batch(
        self,
        source: Path,
        out: Path,
        commit: str,
        batch_id: str,
        issues: list[recovered.Issue],
        *,
        authorized: bool,
    ) -> dict[str, Any]:
        return recovered.prepare_batch(
            self._recovered("parallel", authorized),
            source,
            out,
            commit,
            batch_id,
            issues,
        )

    def recovered_memory_init(self, *, authorized: bool) -> None:
        cfg = self._recovered("memory", authorized)
        assert self._recovered_memory_root is not None
        recovered.ErrorMemory(self._recovered_memory_root, cfg, create=True)

    def recovered_memory_record(
        self,
        *,
        project_sha256: str,
        event_sha256: str,
        commit: str,
        category: str,
        authorized: bool,
        correction_sha256: str | None = None,
        evidence_sha256: str | None = None,
    ) -> str:
        cfg = self._recovered("memory", authorized)
        assert self._recovered_memory_root is not None
        return recovered.ErrorMemory(self._recovered_memory_root, cfg).record(
            project_sha256=project_sha256,
            event_sha256=event_sha256,
            commit=commit,
            category=category,
            correction_sha256=correction_sha256,
            evidence_sha256=evidence_sha256,
            authorized=True,
        )

    def recovered_memory_recall(
        self, project_sha256: str, category: str, *, authorized: bool
    ) -> dict[str, Any]:
        cfg = self._recovered("memory", authorized)
        assert self._recovered_memory_root is not None
        return recovered.ErrorMemory(self._recovered_memory_root, cfg).recall(
            project_sha256, category
        )

    def recovered_selection(
        self,
        *,
        task: str,
        request: dict[str, Any],
        quotes: list[dict[str, Any]],
        quotas: Any,
        now: int,
        authorized: bool,
        document: Any = None,
    ) -> dict[str, Any]:
        cfg = self._recovered("selection", authorized)
        active = self._config.active_model
        if active is None:
            raise ValueError("central active model required")
        return recovered.selection_preview(
            cfg,
            self._config.module("selection"),
            task=task,
            request=request,
            quotes=quotes,
            active_model=active,
            document=self._document(document),
            quotas=quotas,
            now=now,
        )
