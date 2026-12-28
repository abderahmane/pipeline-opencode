"""Host-local V2 runner: real isolated Git preparation, durable Telegram admission.

No inference, publication, arbitrary shell command or automatic replay. A zero
tariff quote is not a provider-enforced zero spend cap.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from opencode_pipeline import v2_legacy_names as legacy
from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_acceptance_resume import read_private
from scripts import v2_ext_backup as backup
from scripts import v2_ext_central_config as central
from scripts import v2_ext_orchestrator as orch
from scripts import v2_ext_performance as perf
from scripts import v2_ext_recovered_lots as recovered
from scripts import v2_ext_routing as routing
from scripts import v2_ext_runner_resume as resume
from scripts import v2_ext_telegram as telegram_api
from scripts import v2_ext_telegram_control as telegram
from scripts import v2_ext_transaction_journal as journal

MAX_STATE = setting('v2_ext_operational_runner.max_state', 1024 * 1024)
INSPECTIONS = frozenset(
    {
        "architecture",
        "architecture_advanced",
        "dependencies",
        "performance",
        "selection",
        "provider_health",
    }
)
SOURCE_INSPECTIONS = frozenset(
    {"architecture", "architecture_advanced", "dependencies"}
)


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    local_git: bool = False
    telegram_poll: bool = False
    project_sha256: str = ""
    max_control_requests: int = 1024
    poll_cycles: int = 20
    inspection_operations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            any(
                type(x) is not bool
                for x in (self.enabled, self.local_git, self.telegram_poll)
            )
            or (
                not self.enabled
                and (self.local_git or self.telegram_poll or self.inspection_operations)
            )
            or type(self.inspection_operations) is not tuple
            or any(
                type(name) is not str or name not in INSPECTIONS
                for name in self.inspection_operations
            )
            or len(set(self.inspection_operations)) != len(self.inspection_operations)
            or not isinstance(self.project_sha256, str)
            or (self.enabled and not routing.pin(self.project_sha256))
            or type(self.max_control_requests) is not int
            or not 1 <= self.max_control_requests <= setting("v2_ext_operational_runner.max_requests_ceiling", 4096)
            or type(self.poll_cycles) is not int
            or not 1 <= self.poll_cycles <= setting("v2_ext_operational_runner.poll_cycles_ceiling", 1000)
        ):
            raise ValueError("invalid operational runner policy")

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Config:
        if not isinstance(data, dict) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("invalid operational settings")
        data = dict(data)
        if "inspection_operations" in data:
            if type(data["inspection_operations"]) is not list:
                raise ValueError("inspection_operations must be a list")
            data["inspection_operations"] = tuple(data["inspection_operations"])
        return cls(**data)


def single_model(cfg: central.Central) -> str:
    if (
        central.parse(cfg.canonical) != cfg
        or not cfg.enabled
        or len(cfg.models) != 1
        or cfg.active_model != cfg.models[0]
    ):
        raise PermissionError("one explicit central active model required")
    return cfg.models[0]


def refuse_inference(cfg: central.Central, purpose: str) -> None:
    model = single_model(cfg)
    if routing.models_for(purpose) != (model,):
        raise PermissionError("route incompatible with single central model")
    # No verified provider-side hard zero-spend mechanism exists in this repo.
    # A local quote, readback or assertion cannot establish that guarantee.
    raise PermissionError("provider zero-spend enforcement unverified")


def require_inference_config(path: Path | None, purpose: str) -> None:
    """Mandatory admission for V2 inference commands; no provider call on refusal."""
    if path is None:
        raise PermissionError("strict central configuration required")
    refuse_inference(central.parse(read_private(path, central.MAX_BYTES)), purpose)


class Lifecycle:
    """One private host state, atomic writes, durable confirmation deduplication."""

    def __init__(
        self, root: Path, config: Config, binding: str, *, create: bool = False
    ):
        if not config.enabled or not routing.pin(binding) or type(create) is not bool:
            raise PermissionError("operational runner disabled or invalid")
        self.root = root.absolute()
        self.config = config
        self.binding = binding
        self.path = self.root / "runner.json"
        self._root()
        with self.lock():
            if create:
                if self.path.exists() or self.path.is_symlink():
                    raise FileExistsError("runner state exists")
                self._write(
                    {
                        "binding": binding,
                        "state": "idle",
                        "revision": 0,
                        "active": False,
                        "requests": [],
                    }
                )
            row = self._read()
            if row["active"]:
                self._blocked(row)

    def _root(self) -> None:
        if self.root.resolve(strict=True) != self.root or not self.root.is_dir():
            raise ValueError("private runner directory required")
        marker = self.root / backup.MARKER
        if marker.exists() or marker.is_symlink():
            raise PermissionError("restored review copy cannot be an operational state")
        st = self.root.stat()
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise ValueError("private runner directory required")

    @contextmanager
    def lock(self, name: str = "runner.lock") -> Iterator[None]:
        self._root()
        if name not in ("runner.lock", "telegram.lock"):
            raise ValueError("invalid runner lock name")
        fd = os.open(
            self.root / name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_uid != os.getuid()
                or st.st_mode & 0o077
            ):
                raise ValueError("invalid runner lock")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict[str, Any]:
        self._root()
        row = perf.parse_input(read_private(self.path, MAX_STATE), max_bytes=MAX_STATE)
        if (
            not isinstance(row, dict)
            or set(row)
            not in (
                {"binding", "state", "revision", "active", "requests"},
                {"binding", "state", "revision", "active", "requests", "operation_id"},
            )
            or (
                "operation_id" in row
                and (
                    row["active"] is not True
                    or not isinstance(row["operation_id"], str)
                    or not re.fullmatch(
                        r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", row["operation_id"]
                    )
                )
            )
            or row["binding"] != self.binding
            or row["state"] not in telegram.STATES
            or type(row["revision"]) is not int
            or not 0 <= row["revision"] < 2**53 - 1
            or type(row["active"]) is not bool
            or not isinstance(row["requests"], list)
            or len(row["requests"]) > self.config.max_control_requests
            or any(not routing.pin(x) for x in row["requests"])
            or len(set(row["requests"])) != len(row["requests"])
        ):
            raise ValueError("invalid runner state")
        return row

    def _write(self, row: dict[str, Any]) -> None:
        raw = resume.canonical(row)
        if len(raw) > MAX_STATE or row["revision"] >= 2**53 - 1:
            raise ValueError("runner state capacity")
        resume.replace_private(self.path, raw)

    def _blocked(self, row: dict[str, Any]) -> None:
        if row["state"] != "blocked":
            row["state"] = "blocked"
            row["revision"] += 1
            self._write(row)

    def snapshot(self) -> telegram.Snapshot:
        try:
            with self.lock():
                row = self._read()
                if row["active"]:
                    self._blocked(row)
        except BlockingIOError:
            row = self._read()
        return telegram.Snapshot(row["state"], row["revision"])

    def request(self, action: str, expected_revision: int, request_id: str) -> bool:
        if (
            action not in telegram.TRANSITIONS
            or type(expected_revision) is not int
            or not isinstance(request_id, str)
            or not re.fullmatch(r"[0-9a-f]{32}", request_id)
        ):
            return False
        pin = hashlib.sha256(request_id.encode()).hexdigest()
        try:
            with self.lock():
                row = self._read()
                if row["active"]:
                    self._blocked(row)
                    return False
                target = telegram.TRANSITIONS[action].get(row["state"])
                if (
                    target is None
                    or row["revision"] != expected_revision
                    or pin in row["requests"]
                    or len(row["requests"]) >= self.config.max_control_requests
                ):
                    return False
                row["state"] = target
                row["requests"].append(pin)
                row["revision"] += 1
                self._write(row)
                return True
        except BlockingIOError:
            return False

    def execute(
        self, call: Callable[[], dict[str, Any]], *, operation_id: str | None = None
    ) -> dict[str, Any]:
        if operation_id is not None:
            journal._id(operation_id)
        with self.lock():
            row = self._read()
            if row["active"]:
                self._blocked(row)
                raise PermissionError("interrupted work needs operator reconciliation")
            if row["state"] != "running":
                raise PermissionError("runner not accepting local work")
            row["active"] = True
            if operation_id is not None:
                row["operation_id"] = operation_id
            row["revision"] += 1
            self._write(row)
            try:
                result = call()
                row["state"] = (
                    "running" if result.get("status") == "prepared" else "failed"
                )
            except (journal.DuplicateOperation, journal.CapacityExceeded):
                # Admission was refused before the Git callback.
                row["active"] = False
                row.pop("operation_id", None)
                row["revision"] += 1
                self._write(row)
                raise
            except BaseException:
                self._blocked(row)
                raise
            row["active"] = False
            row.pop("operation_id", None)
            row["revision"] += 1
            self._write(row)
            return result


def validated_binding(
    cfg: Config, c2: central.Central, c3: orch.Config, c4: journal.Config
) -> tuple[str, str]:
    model = single_model(c2)
    if (
        not cfg.enabled
        or not cfg.local_git
        or not c3.enabled
        or set(c3.operations) - {"recovered", "telegram_control"}
        != set(cfg.inspection_operations)
        or "recovered" not in c3.operations
    ):
        raise PermissionError("local runner configuration required")
    if not c4.enabled or not c4.deduplicate_issues or c4.operations != ("recovered",):
        raise PermissionError("protected local batch journal required")
    rc = c2.module("recovered")
    if not rc.enabled or not rc.parallel or rc.memory or rc.selection:
        raise PermissionError(
            "local Git runner requires parallel preparation only; separate memory/selection adapters"
        )
    if any(not c2.module(n).enabled for n in c3.operations):
        raise ValueError("runner operations require enabled central modules")
    if (
        "provider_health" in cfg.inspection_operations
        and "selection" not in cfg.inspection_operations
    ):
        raise ValueError("health inspection requires selection inspection")
    if cfg.telegram_poll != ("telegram_control" in c3.operations):
        raise ValueError("Telegram configuration mismatch")
    settings = asdict(cfg)
    # Preserve the C8 state binding for existing policies with inspections OFF.
    if not cfg.inspection_operations:
        settings.pop("inspection_operations")
    binding = routing.fingerprint(
        {
            "runner": settings,
            "central": c2.digest,
            "orchestrator": asdict(c3),
            "journal": asdict(c4),
        }
    )
    return model, binding


class Runner:
    def __init__(
        self,
        root: Path,
        cfg: Config,
        c2: central.Central,
        c3: orch.Config,
        c4: journal.Config,
        *,
        create: bool = False,
        started: int,
    ):
        self.model, binding = validated_binding(cfg, c2, c3, c4)
        self._central, self._journal_config = c2, c4
        self.cfg = cfg
        self.lifecycle = Lifecycle(root, cfg, binding, create=create)
        self.facade = orch.Orchestrator(
            c2,
            c3,
            telegram_backend=self.lifecycle if cfg.telegram_poll else None,
            telegram_started=started if cfg.telegram_poll else None,
        )
        self.journal = journal.Journal(root, c4, create=create)
        self.adapter = journal.TransactionalOrchestrator(self.facade, self.journal)

    def migrate_inspections(
        self,
        cfg: Config,
        c2: central.Central,
        c3: orch.Config,
        *,
        expected_revision: int,
        authorized: bool,
        quiescent: bool,
    ) -> dict[str, Any]:
        """Rebind only inspection policy; never rewrite the issue journal."""
        if (
            authorized is not True
            or quiescent is not True
            or type(expected_revision) is not int
        ):
            raise PermissionError("explicit quiescent migration approval required")
        model, binding = validated_binding(cfg, c2, c3, self._journal_config)
        old_settings, new_settings = asdict(self.cfg), asdict(cfg)
        old_settings.pop("inspection_operations")
        new_settings.pop("inspection_operations")
        changed = set(self.cfg.inspection_operations) ^ set(cfg.inspection_operations)
        if (
            model != self.model
            or old_settings != new_settings
            or binding == self.lifecycle.binding
            or not changed
            or any(
                self._central.module(n) != c2.module(n)
                for n in central.NAMES
                if n not in changed
            )
        ):
            raise ValueError(
                "migration restricted to inspection activation/deactivation"
            )
        with self.lifecycle.lock("telegram.lock"), self.lifecycle.lock():
            row = self.lifecycle._read()
            if (
                row["state"] not in ("idle", "stopped")
                or row["active"]
                or row["revision"] != expected_revision
                or self.journal.pending()
            ):
                raise PermissionError(
                    "migration requires idle/stopped runner and settled journal"
                )
            row["binding"] = binding
            row["revision"] += 1
            self.lifecycle._write(row)
        return {
            "status": "migrated",
            "revision": row["revision"],
            "state": row["state"],
            "resume_authorized": False,
            "production_ready": False,
            "inference_authorized": False,
        }

    def inspect_local(
        self,
        operation: str,
        *,
        authorized: bool,
        source: Path | None = None,
        snapshot: Path | None = None,
        document: Any = None,
        quotas: Any = None,
        now: int | None = None,
        revision: str | None = None,
        last_switch_at: int | None = None,
    ) -> dict[str, Any]:
        """Explicit local inspection; no lifecycle transition or provider request."""
        if authorized is not True or operation not in self.cfg.inspection_operations:
            raise PermissionError("local inspection not admitted")
        with self.lifecycle.lock():
            row = self.lifecycle._read()
            if row["active"] or row["state"] == "blocked":
                raise PermissionError("runner requires reconciliation")
            if operation in SOURCE_INSPECTIONS:
                if (
                    source is None
                    or any(
                        value is not None
                        for value in (document, quotas, now, revision, last_switch_at)
                    )
                    or (snapshot is not None and operation != "dependencies")
                ):
                    raise ValueError("invalid source inspection arguments")
                source = self._inspection_path(source, directory=True)
                if operation == "architecture":
                    result = self.facade.architecture(source)
                elif operation == "architecture_advanced":
                    result = self.facade.architecture_advanced(source)
                else:
                    if snapshot is not None:
                        snapshot = self._inspection_path(snapshot, directory=False)
                    result = self.facade.dependencies(source, snapshot)
            else:
                if (
                    source is not None
                    or snapshot is not None
                    or document is None
                    or type(now) is not int
                    or now < 0
                ):
                    raise ValueError("explicit historical document and time required")
                if operation == "performance":
                    if any(
                        value is not None
                        for value in (quotas, revision, last_switch_at)
                    ):
                        raise ValueError("unexpected performance arguments")
                    result = self.facade.performance(document=document, now=now)
                elif operation == "selection":
                    if (
                        quotas is None
                        or revision is not None
                        or last_switch_at is not None
                    ):
                        raise ValueError("invalid selection arguments")
                    result = self.facade.selection_preview(
                        document=document, quotas=quotas, now=now
                    )
                else:
                    if quotas is None or revision is None:
                        raise ValueError("invalid health arguments")
                    result = self.facade.health_preview(
                        document=document,
                        quotas=quotas,
                        now=now,
                        revision=revision,
                        last_switch_at=last_switch_at,
                        coverage_complete=False,
                    )
            return {
                "status": "INSPECTED",
                "operation": operation,
                "result": result,
                "production_ready": False,
                "inference_authorized": False,
            }

    def _inspection_path(self, path: Path, *, directory: bool) -> Path:
        absolute = path.absolute()
        state = self.lifecycle.root
        if (
            absolute.resolve(strict=True) != absolute
            or absolute.is_relative_to(state)
            or state.is_relative_to(absolute)
            or not (absolute.is_dir() if directory else absolute.is_file())
        ):
            raise ValueError(
                "inspection path must be separate from private runner state"
            )
        return absolute

    def prepare(
        self,
        source: Path,
        out: Path,
        commit: str,
        batch: str,
        issues: list[recovered.Issue],
        *,
        operation_id: str,
        authorized: bool,
    ) -> dict[str, Any]:
        if authorized is not True:
            raise PermissionError("trusted host authorization required")
        snapshot = list(issues)
        digest = routing.fingerprint(
            {
                "project": self.cfg.project_sha256,
                "source": str(source.absolute()),
                "out": str(out.absolute()),
                "commit": commit,
                "batch": batch,
                "issues": [asdict(i) for i in snapshot],
            }
        )
        return self.lifecycle.execute(
            lambda: self.adapter.execute(
                "recovered_prepare_batch",
                source,
                out,
                commit,
                batch,
                snapshot,
                operation_id=operation_id,
                request_sha256=digest,
                project_sha256=self.cfg.project_sha256,
                authorized=True,
            ),
            operation_id=operation_id,
        )

    def reconcile(
        self,
        operation_id: str,
        *,
        outcome: str,
        evidence_sha256: str,
        expected_revision: int,
        authorized: bool,
        quiescent: bool,
    ) -> None:
        """Explicit host-only recovery; no retry and no release of reservations."""
        if (
            authorized is not True
            or quiescent is not True
            or not routing.pin(evidence_sha256)
            or outcome not in ("completed", "not_executed")
            or type(expected_revision) is not int
        ):
            raise PermissionError("reconciliation requires operator evidence")
        with self.lifecycle.lock():
            row = self.lifecycle._read()
            if (
                row["state"] != "blocked"
                or not row["active"]
                or row["revision"] != expected_revision
                or row.get("operation_id") != operation_id
            ):
                raise PermissionError("stale or non-interrupted runner")
            pending = self.journal.pending()
            entry = self.journal.status(operation_id)
            if (
                entry is None
                or entry["operation"] != "recovered"
                or entry["config_sha256"] != self.facade.status()["config_sha256"]
                or any(item["operation_id"] != operation_id for item in pending)
            ):
                raise PermissionError("ambiguous journal; keep runner blocked")
            if entry["state"] in ("in_progress", "uncertain"):
                if entry["state"] == "in_progress":
                    self.journal.mark_interrupted(
                        operation_id, authorized=True, quiescent=True
                    )
                self.journal.reconcile(
                    operation_id,
                    outcome=outcome,
                    evidence_sha256=evidence_sha256,
                    authorized=True,
                )
            elif not (
                entry["state"] == "reconciled_" + outcome
                and entry["evidence_sha256"] == evidence_sha256
            ):
                raise PermissionError("journal outcome not reconcilable")
            row["active"] = False
            row.pop("operation_id", None)
            row["state"] = "stopped"
            row["revision"] += 1
            self.lifecycle._write(row)

    def poll(
        self, api: Any, *, authorized: bool, clock: Callable[[], float] = time.time
    ) -> int | None:
        if not self.cfg.telegram_poll or authorized is not True:
            raise PermissionError("Telegram polling disabled or not authorized")
        offset = None
        with self.lifecycle.lock("telegram.lock"):
            for _ in range(self.cfg.poll_cycles):
                offset = self.facade.telegram_poll_once(
                    api, offset, clock=clock, authorized=True
                )
        return offset

    def status(self) -> dict[str, Any]:
        row = self.lifecycle.snapshot()
        return {
            "state": row.state,
            "revision": row.revision,
            "active_model": self.model,
            "inference_authorized": False,
            "production_ready": False,
            "published": False,
        }


def _load(path: Path) -> Any:
    return perf.parse_input(read_private(path, MAX_STATE), max_bytes=MAX_STATE)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "config", "central", "orchestrator", "journal"):
        p.add_argument("--" + name, type=Path, required=True)
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("init")
    sub.add_parser("status")
    control = sub.add_parser("control")
    control.add_argument("command", choices=tuple(telegram.TRANSITIONS))
    control.add_argument("--authorize", action="store_true")
    prepare = sub.add_parser("prepare")
    for name in ("source", "out", "issues"):
        prepare.add_argument("--" + name, type=Path, required=True)
    for name in ("commit", "batch", "operation-id"):
        prepare.add_argument("--" + name, required=True)
    prepare.add_argument("--authorize", action="store_true")
    reconcile = sub.add_parser("reconcile")
    reconcile.add_argument("--operation-id", required=True)
    reconcile.add_argument(
        "--outcome", choices=("completed", "not_executed"), required=True
    )
    reconcile.add_argument("--evidence-sha256", required=True)
    reconcile.add_argument("--expected-revision", type=int, required=True)
    reconcile.add_argument("--authorize", action="store_true")
    reconcile.add_argument("--quiescent", action="store_true")
    inspect = sub.add_parser("inspect-local")
    inspect.add_argument("operation", choices=sorted(INSPECTIONS))
    for name in ("source", "snapshot", "document", "quotas"):
        inspect.add_argument("--" + name, type=Path)
    inspect.add_argument("--now", type=int)
    inspect.add_argument("--revision")
    inspect.add_argument("--last-switch-at", type=int)
    inspect.add_argument("--authorize", action="store_true")
    migrate = sub.add_parser("migrate-inspections")
    for name in ("new-config", "new-central", "new-orchestrator"):
        migrate.add_argument("--" + name, type=Path, required=True)
    migrate.add_argument("--expected-revision", type=int, required=True)
    migrate.add_argument("--authorize", action="store_true")
    migrate.add_argument("--quiescent", action="store_true")
    poll = sub.add_parser("telegram")
    poll.add_argument("--authorize", action="store_true")
    a = p.parse_args(argv)
    try:
        runner = Runner(
            a.root,
            Config.from_mapping(_load(a.config)),
            central.parse(read_private(a.central, MAX_STATE)),
            orch.Config.from_mapping(_load(a.orchestrator)),
            journal.Config.from_mapping(_load(a.journal)),
            create=a.action == "init",
            started=int(time.time()),
        )
        if a.action == "control":
            if a.authorize is not True:
                raise PermissionError("host approval required")
            import secrets

            snapshot = runner.lifecycle.snapshot()
            if not runner.lifecycle.request(
                a.command, snapshot.revision, secrets.token_hex(16)
            ):
                raise PermissionError("transition refused")
        elif a.action == "prepare":
            raw = _load(a.issues)
            if not isinstance(raw, list) or not all(
                isinstance(i, dict)
                and set(i) == {"issue_id", "paths"}
                and isinstance(i["paths"], list)
                for i in raw
            ):
                raise ValueError("invalid issue inventory")
            result = runner.prepare(
                a.source,
                a.out,
                a.commit,
                a.batch,
                [recovered.Issue(i["issue_id"], tuple(i["paths"])) for i in raw],
                operation_id=a.operation_id,
                authorized=a.authorize,
            )
            print(json.dumps(result, sort_keys=True))
            return int(result.get("status") != "prepared")
        elif a.action == "reconcile":
            runner.reconcile(
                a.operation_id,
                outcome=a.outcome,
                evidence_sha256=a.evidence_sha256,
                expected_revision=a.expected_revision,
                authorized=a.authorize,
                quiescent=a.quiescent,
            )
        elif a.action == "migrate-inspections":
            result = runner.migrate_inspections(
                Config.from_mapping(_load(a.new_config)),
                central.parse(read_private(a.new_central, MAX_STATE)),
                orch.Config.from_mapping(_load(a.new_orchestrator)),
                expected_revision=a.expected_revision,
                authorized=a.authorize,
                quiescent=a.quiescent,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        elif a.action == "inspect-local":
            if (
                a.authorize is not True
                or a.operation not in runner.cfg.inspection_operations
            ):
                raise PermissionError("local inspection not admitted")
            result = runner.inspect_local(
                a.operation,
                authorized=a.authorize,
                source=a.source,
                snapshot=a.snapshot,
                document=_load(a.document) if a.document else None,
                quotas=_load(a.quotas) if a.quotas else None,
                now=a.now,
                revision=a.revision,
                last_switch_at=a.last_switch_at,
            )
            print(json.dumps(result, sort_keys=True))
            return 0
        elif a.action == "telegram":
            if not runner.cfg.telegram_poll or a.authorize is not True:
                raise PermissionError("Telegram requires explicit authorization")
            token = legacy.consume("V2_TELEGRAM_TOKEN")
            runner.poll(telegram_api.BotAPI(token), authorized=True)
        print(json.dumps(runner.status(), sort_keys=True))
        return 0
    except Exception as exc:
        # Fixed categories only: exceptions may contain paths or credentials.
        if isinstance(exc, BlockingIOError):
            code = "busy"
        elif isinstance(exc, PermissionError):
            code = "not-authorized"
        elif isinstance(exc, ValueError):
            code = "invalid-input-or-state"
        elif isinstance(exc, FileNotFoundError):
            code = "missing-file"
        elif isinstance(exc, FileExistsError):
            code = "already-exists"
        elif isinstance(exc, OSError):
            code = "host-io-error"
        else:
            code = "unexpected-error"
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "error_code": code,
                    "production_ready": False,
                    "inference_authorized": False,
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
