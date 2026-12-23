"""Explicit C10 operator maintenance on an existing runner; no inference or replay."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_acceptance_resume import read_private
from scripts import v3_backup as backup
from scripts import v3_central_config as central
from scripts import v3_dashboard_auto as dashboard
from scripts import v3_dependencies_live as live
from scripts import v3_independent_audit as audit
from scripts import v3_operational_runner as runner
from scripts import v3_orchestrator as orch
from scripts import v3_performance as perf
from scripts import v3_recovered_lots as recovered
from scripts import v3_routing as routing
from scripts import v3_runner_resume as resume
from scripts import v3_transaction_journal as journal

OPERATIONS = frozenset(
    {"dashboard_auto", "backup", "memory", "independent_audit", "dependencies_live"}
)
MODULES = {"memory": "recovered"} | {
    name: name for name in OPERATIONS if name != "memory"
}


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    project_sha256: str = ""
    operations: tuple[str, ...] = ()
    backup_store: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or not isinstance(self.project_sha256, str)
            or (self.enabled and not routing.pin(self.project_sha256))
            or type(self.operations) is not tuple
            or any(type(n) is not str or n not in OPERATIONS for n in self.operations)
            or len(set(self.operations)) != len(self.operations)
            or (not self.enabled and (self.operations or self.backup_store is not None))
            or (("backup" in self.operations) != (self.backup_store is not None))
            or (
                self.backup_store is not None
                and (
                    not isinstance(self.backup_store, str)
                    or not Path(self.backup_store).is_absolute()
                )
            )
        ):
            raise ValueError("invalid maintenance settings")

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> Config:
        if not isinstance(value, dict) or set(value) - {f.name for f in fields(cls)}:
            raise ValueError("unknown maintenance settings")
        data = dict(value)
        if "operations" in data:
            if not isinstance(data["operations"], list):
                raise ValueError("operation list required")
            data["operations"] = tuple(data["operations"])
        return cls(**data)


class Maintenance:
    def __init__(self, host: runner.Runner, cfg: Config, c2: central.Central):
        if (
            not cfg.enabled
            or cfg.project_sha256 != host.cfg.project_sha256
            or runner.single_model(c2) != host.model
            or {n for n in central.NAMES if c2.module(n).enabled}
            != {MODULES[n] for n in cfg.operations}
        ):
            raise PermissionError("maintenance policy mismatch")
        if "memory" in cfg.operations:
            rc = c2.module("recovered")
            if not rc.memory or any(
                getattr(rc, n)
                for n in (
                    "autocorrect",
                    "catalog",
                    "audit",
                    "ci",
                    "parallel",
                    "selection",
                )
            ):
                raise ValueError("memory-only recovered policy required")
        if (
            "independent_audit" in cfg.operations
            and c2.module("independent_audit").allow_dispatch
        ):
            raise PermissionError("audit dispatch forbidden")
        if "backup" in cfg.operations:
            paths = set(c2.module("backup").paths)
            if not {"runner.json", "journal.sqlite3"} <= paths or any(
                p
                not in {
                    "runner.json",
                    "journal.sqlite3",
                    "maintenance-memory/errors.sqlite3",
                    "maintenance-dashboard/history.json",
                    "maintenance-dashboard/latest.json",
                    "maintenance-dashboard/latest.html",
                    "maintenance-dashboard-clock.json",
                    "maintenance-backup-clock.json",
                }
                and not (
                    p.startswith("maintenance-audit/")
                    and routing.pin(
                        p.removeprefix("maintenance-audit/").removesuffix(".json")
                    )
                    and p.endswith(".json")
                )
                for p in paths
            ):
                raise ValueError("explicit state backup paths required")
        self.host = host
        self.cfg = cfg
        self.c2 = c2
        self.root = host.lifecycle.root
        self.binding = routing.fingerprint(
            {"project": cfg.project_sha256, "central": c2.digest}
        )

    @contextmanager
    def _admit(
        self, operation: str, authorized: bool, *, quiescent: bool = False
    ) -> Iterator[None]:
        if authorized is not True or operation not in self.cfg.operations:
            raise PermissionError("maintenance not authorized")
        with self.host.lifecycle.lock("telegram.lock"), self.host.lifecycle.lock():
            row = self.host.lifecycle._read()
            if (
                row["active"]
                or row["state"] == "blocked"
                or self.host.journal.pending()
            ):
                raise PermissionError("unsettled runner state")
            if quiescent and row["state"] not in ("idle", "stopped"):
                raise PermissionError("stopped or idle runner required")
            yield

    def _directory(self, name: str, *, create: bool = False) -> Path:
        path = self.root / name
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        return backup._root(path)

    def _read(self, path: Path) -> Any:
        return perf.parse_input(
            read_private(path, runner.MAX_STATE), max_bytes=runner.MAX_STATE
        )

    def _clock(self, name: str, now: int) -> int | None:
        if type(now) is not int or not 1 <= now <= 2**53 - 1:
            raise ValueError("invalid clock")
        try:
            row = self._read(self.root / name)
        except FileNotFoundError:
            return None
        if (
            not isinstance(row, dict)
            or set(row) != {"last_success"}
            or type(row["last_success"]) is not int
            or not 1 <= row["last_success"] <= now
        ):
            raise ValueError("invalid persisted clock")
        return int(row["last_success"])

    def dashboard_refresh(
        self, document: Any, *, now: int, authorized: bool
    ) -> dict[str, Any]:
        with self._admit("dashboard_auto", authorized):
            cfg = self.c2.module("dashboard_auto")
            last = self._clock("maintenance-dashboard-clock.json", now)
            if last is not None and now - last < cfg.interval_seconds:
                return {"status": "not_due"}
            path = self._directory("maintenance-dashboard", create=True)
            result = dashboard.Dashboard(cfg, path, wall=lambda: float(now)).refresh(
                lambda: document
            )
            if result.get("status") == "published":
                resume.replace_private(
                    self.root / "maintenance-dashboard-clock.json",
                    resume.canonical({"last_success": now}),
                )
            return result

    def memory_init(self, *, authorized: bool) -> dict[str, Any]:
        with self._admit("memory", authorized):
            recovered.ErrorMemory(
                self._directory("maintenance-memory", create=True),
                self.c2.module("recovered"),
                create=True,
            )
            return {"status": "initialized"}

    def memory_record(
        self, evidence: dict[str, Any], *, authorized: bool
    ) -> dict[str, Any]:
        with self._admit("memory", authorized):
            if (
                not isinstance(evidence, dict)
                or not {"event_sha256", "commit", "category"} <= set(evidence)
                or set(evidence)
                - {
                    "event_sha256",
                    "commit",
                    "category",
                    "correction_sha256",
                    "evidence_sha256",
                }
            ):
                raise ValueError("invalid memory record")
            status = recovered.ErrorMemory(
                self._directory("maintenance-memory"), self.c2.module("recovered")
            ).record(
                project_sha256=self.cfg.project_sha256, authorized=True, **evidence
            )
            return {"status": status, "automatic_reuse_authorized": False}

    def memory_recall(self, category: str, *, authorized: bool) -> dict[str, Any]:
        with self._admit("memory", authorized):
            return recovered.ErrorMemory(
                self._directory("maintenance-memory"), self.c2.module("recovered")
            ).recall(self.cfg.project_sha256, category)

    def _backup(self) -> backup.Backup:
        assert self.cfg.backup_store is not None
        store = self.host._inspection_path(Path(self.cfg.backup_store), directory=True)
        return backup.Backup(self.c2.module("backup"), self.root, store)

    def backup_tick(
        self, *, now: int, authorized: bool, quiescent: bool
    ) -> dict[str, Any]:
        if quiescent is not True:
            raise PermissionError("operator quiescence required")
        with self._admit("backup", authorized, quiescent=True):
            last = self._clock("maintenance-backup-clock.json", now)
            adapter = self._backup()
            for path in (
                self.root / "journal.sqlite3",
                self.root / "maintenance-memory/errors.sqlite3",
            ):
                for suffix in ("-wal", "-shm", "-journal"):
                    sidecar = Path(str(path) + suffix)
                    if sidecar.exists() or sidecar.is_symlink():
                        raise PermissionError("SQLite sidecar present")
            with self.host.journal._transaction():
                result = adapter.tick(now=now, last_success=last, quiescent=True)
            if result.get("status") == "saved":
                resume.replace_private(
                    self.root / "maintenance-backup-clock.json",
                    resume.canonical({"last_success": now}),
                )
            return result

    def restore_review(
        self,
        archive: Path,
        sha256: str,
        target: Path,
        *,
        authorized: bool,
        quiescent: bool,
    ) -> dict[str, Any]:
        if quiescent is not True:
            raise PermissionError("operator quiescence required")
        with self._admit("backup", authorized, quiescent=True):
            return self._backup().restore(
                archive, sha256, self.host._inspection_path(target, directory=True)
            )

    def audit_prepare(
        self, candidate: str, evidence: dict[str, str], *, now: int, authorized: bool
    ) -> dict[str, Any]:
        with self._admit("independent_audit", authorized):
            result = audit.Controller(self.c2.module("independent_audit")).prepare(
                candidate_sha256=candidate, evidence=evidence, now=now
            )
            request = result["request"]
            key = result["request_sha256"]
            path = self._directory("maintenance-audit", create=True) / (key + ".json")
            backup._write_new(
                path,
                resume.canonical(
                    {"binding": self.binding, "request": request, "receipt": None}
                ),
            )
            backup._sync_dir(path.parent)
            return {
                "request": request,
                "request_sha256": key,
                "dispatch_authorized": False,
            }

    def audit_accept(
        self,
        key: str,
        report: dict[str, Any],
        signature: str,
        candidate: str,
        evidence: dict[str, str],
        *,
        now: int,
        authorized: bool,
    ) -> dict[str, Any]:
        with self._admit("independent_audit", authorized):
            if not routing.pin(key):
                raise ValueError("invalid audit request hash")
            path = self._directory("maintenance-audit") / (key + ".json")
            state = self._read(path)
            if (
                not isinstance(state, dict)
                or set(state) != {"binding", "request", "receipt"}
                or state["binding"] != self.binding
                or state["receipt"] is not None
                or audit.digest(state["request"]) != key
            ):
                raise ValueError("audit identity changed or receipt already consumed")
            result = audit.Controller.resume_review_only(
                self.c2.module("independent_audit"), state["request"]
            ).accept(
                report,
                signature,
                candidate_sha256=candidate,
                evidence=evidence,
                now=now,
            )
            state["receipt"] = result
            resume.replace_private(path, resume.canonical(state))
            return result

    def dependencies_live(
        self,
        source: Path,
        *,
        authorized: bool,
        authorize_network: bool,
        transport: live.Transport | None = None,
    ) -> dict[str, Any]:
        if authorize_network is not True:
            raise PermissionError("explicit network approval required")
        with self._admit("dependencies_live", authorized):
            return live.scan(
                self.host._inspection_path(source, directory=True),
                self.c2.module("dependencies_live"),
                transport=transport,
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "root",
        "config",
        "central",
        "orchestrator",
        "journal",
        "maintenance",
        "maintenance-central",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in (
        "dashboard",
        "memory-init",
        "memory-record",
        "memory-recall",
        "backup",
        "restore-review",
        "audit-prepare",
        "audit-accept",
        "dependencies-live",
    ):
        p = sub.add_parser(action)
        p.add_argument("--authorize", action="store_true")
        if action in ("dashboard", "memory-record"):
            p.add_argument("--document", type=Path, required=True)
        if action == "memory-recall":
            p.add_argument("--category", required=True)
        if action in ("backup", "restore-review"):
            p.add_argument("--quiescent", action="store_true")
        if action == "restore-review":
            p.add_argument("--archive", type=Path, required=True)
            p.add_argument("--sha256", required=True)
            p.add_argument("--target", type=Path, required=True)
        if action in ("audit-prepare", "audit-accept"):
            p.add_argument("--candidate", required=True)
            p.add_argument("--evidence", type=Path, required=True)
        if action == "audit-accept":
            for name in ("report", "signature"):
                p.add_argument("--" + name, type=Path, required=True)
            p.add_argument("--request-sha256", required=True)
        if action == "dependencies-live":
            p.add_argument("--source", type=Path, required=True)
            p.add_argument("--authorize-network", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.authorize is not True:
            raise PermissionError("maintenance approval required")
        now = int(time.time())
        host = runner.Runner(
            args.root,
            runner.Config.from_mapping(runner._load(args.config)),
            central.parse(read_private(args.central, central.MAX_BYTES)),
            orch.Config.from_mapping(runner._load(args.orchestrator)),
            journal.Config.from_mapping(runner._load(args.journal)),
            started=now,
        )
        m = Maintenance(
            host,
            Config.from_mapping(runner._load(args.maintenance)),
            central.parse(read_private(args.maintenance_central, central.MAX_BYTES)),
        )
        action = args.action
        if action == "dashboard":
            result = m.dashboard_refresh(
                runner._load(args.document), now=now, authorized=True
            )
        elif action == "memory-init":
            result = m.memory_init(authorized=True)
        elif action == "memory-record":
            result = m.memory_record(runner._load(args.document), authorized=True)
        elif action == "memory-recall":
            result = m.memory_recall(args.category, authorized=True)
        elif action == "backup":
            result = m.backup_tick(now=now, authorized=True, quiescent=args.quiescent)
        elif action == "restore-review":
            result = m.restore_review(
                args.archive,
                args.sha256,
                args.target,
                authorized=True,
                quiescent=args.quiescent,
            )
        elif action == "audit-prepare":
            result = m.audit_prepare(
                args.candidate, runner._load(args.evidence), now=now, authorized=True
            )
        elif action == "audit-accept":
            result = m.audit_accept(
                args.request_sha256,
                runner._load(args.report),
                read_private(args.signature, 256).decode("ascii").strip(),
                args.candidate,
                runner._load(args.evidence),
                now=now,
                authorized=True,
            )
        else:
            result = m.dependencies_live(
                args.source, authorized=True, authorize_network=args.authorize_network
            )
        print(
            json.dumps(
                {
                    "result": result,
                    "production_ready": False,
                    "inference_authorized": False,
                },
                sort_keys=True,
            )
        )
        return 0
    except Exception:
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "production_ready": False,
                    "inference_authorized": False,
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
