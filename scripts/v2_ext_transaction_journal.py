"""Durable at-most-once admission for trusted C3 runner callbacks.

An external effect and a local commit cannot be atomic. Uncertain operations
are never automatically replayed. A trusted runner must supply stable IDs.
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from scripts.v2_ext_orchestrator import OPERATIONS, Orchestrator
from scripts.v2_ext_recovered_lots import Issue

T = TypeVar("T")


class DuplicateOperation(RuntimeError):
    pass


class IdentityConflict(DuplicateOperation):
    pass


class DuplicateIssue(DuplicateOperation):
    pass


class CapacityExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    operations: tuple[str, ...] = ()
    max_records: int = 100_000
    busy_timeout_ms: int = 5_000
    deduplicate_issues: bool = False
    max_issue_reservations: int = 100_000

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.operations) is not tuple
            or any(type(n) is not str or n not in OPERATIONS for n in self.operations)
            or len(set(self.operations)) != len(self.operations)
            or (not self.enabled and self.operations)
            or type(self.deduplicate_issues) is not bool
            or (self.deduplicate_issues and "recovered" not in self.operations)
        ):
            raise ValueError("invalid journal policy")
        for key in ("max_records", "busy_timeout_ms"):
            if type(getattr(self, key)) is not int or getattr(self, key) <= 0:
                raise ValueError(key)
        if (
            type(self.max_issue_reservations) is not int
            or not 1 <= self.max_issue_reservations <= 1_000_000
        ):
            raise ValueError("invalid issue reservation capacity")
        if self.busy_timeout_ms > 2_147_483_647:
            raise ValueError("SQLite busy timeout out of range")

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> Config:
        if not isinstance(value, dict) or set(value) - {
            "enabled",
            "operations",
            "max_records",
            "busy_timeout_ms",
            "deduplicate_issues",
            "max_issue_reservations",
        }:
            raise ValueError("invalid journal settings")
        data = dict(value)
        if "operations" in data:
            if not isinstance(data["operations"], list):
                raise ValueError("operations must be a list")
            data["operations"] = tuple(data["operations"])
        return cls(**data)


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value
    ):
        raise ValueError("invalid opaque operation ID")
    return value


def _digest(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("invalid SHA-256")
    return value


def _approval(authorized: bool) -> None:
    if authorized is not True:
        raise PermissionError("trusted runner approval required")


def _issue_key(issue_id: str) -> str:
    if not isinstance(issue_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", issue_id
    ):
        raise ValueError("invalid stable issue ID")
    return hashlib.sha256(issue_id.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class IssueGroup:
    project_sha256: str
    issue_ids: tuple[str, ...]

    def keys(self) -> tuple[tuple[str, str], ...]:
        project = _digest(self.project_sha256)
        if not isinstance(self.issue_ids, tuple) or not 1 <= len(self.issue_ids) <= 64:
            raise ValueError("invalid issue group")
        keys = tuple((project, _issue_key(i)) for i in self.issue_ids)
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate issue in group")
        return keys


class Journal:
    def __init__(
        self,
        root: Path,
        config: Config,
        *,
        create: bool = False,
        issue_history: tuple[tuple[str, str], ...] | None = None,
    ):
        """Explicit opt-in schema migration; prior issue identities need operator reconciliation."""

        if not isinstance(config, Config) or not config.enabled:
            raise PermissionError("transaction journal disabled")
        if issue_history is not None and (
            not config.deduplicate_issues
            or not isinstance(issue_history, tuple)
            or len(issue_history) > config.max_issue_reservations
        ):
            raise ValueError("invalid historical issue reservation import")
        self.config = config
        self.root = root.absolute()
        self.path = self.root / "journal.sqlite3"
        self._check_root()
        if type(create) is not bool:
            raise ValueError("invalid create flag")
        # First initialization must be explicit; a missing journal on restart is not empty history.
        if create:
            fd = os.open(
                self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600
            )
            os.close(fd)
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2):
                raise ValueError("unsupported journal schema")
            if version == 0:
                if not create:
                    raise ValueError("uninitialized journal; manual recovery required")
                if db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall():
                    raise ValueError("unrecognized journal schema")
                db.execute("""CREATE TABLE operations (
                    operation_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                    config_sha256 TEXT NOT NULL, request_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('in_progress','completed','uncertain',
                        'reconciled_completed','reconciled_not_executed')),
                    created_at_ns INTEGER NOT NULL, updated_at_ns INTEGER NOT NULL,
                    evidence_sha256 TEXT)""")
                db.execute("PRAGMA user_version=1")
                version = 1
            if version == 2:
                # A missing table must not be recreated as empty history.
                db.execute(
                    "SELECT project_sha256,issue_sha256,operation_id FROM issue_reservations LIMIT 0"
                )
                complete = self._coverage_complete(db)
                if config.deduplicate_issues and not complete:
                    if issue_history is None:
                        raise ValueError(
                            "review unguarded recovered operations before reactivation"
                        )
                    self._import_history(db, issue_history)
                    db.execute(
                        "UPDATE issue_guard_state SET complete=1 WHERE singleton=1"
                    )
                elif issue_history is not None:
                    raise ValueError(
                        "history import only during migration or coverage recovery"
                    )
            elif config.deduplicate_issues:
                if (
                    issue_history is None
                    and db.execute(
                        "SELECT 1 FROM operations WHERE operation='recovered' LIMIT 1"
                    ).fetchone()
                    is not None
                ):
                    raise ValueError(
                        "review prior recovered operations and supply explicit issue history"
                    )
                db.execute("""CREATE TABLE issue_reservations (
                    project_sha256 TEXT NOT NULL, issue_sha256 TEXT NOT NULL,
                    operation_id TEXT REFERENCES operations(operation_id),
                    PRIMARY KEY(project_sha256,issue_sha256))""")
                db.execute("""CREATE TABLE issue_guard_state (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    complete INTEGER NOT NULL CHECK(complete IN (0,1)))""")
                db.execute("INSERT INTO issue_guard_state VALUES (1,1)")
                self._import_history(db, issue_history or ())
                db.execute("PRAGMA user_version=2")

    @staticmethod
    def _coverage_complete(db: sqlite3.Connection) -> bool:
        row = db.execute(
            "SELECT complete FROM issue_guard_state WHERE singleton=1"
        ).fetchone()
        if row is None or row[0] not in (0, 1):
            raise ValueError("invalid issue history coverage state")
        return bool(row[0])

    def _import_history(
        self, db: sqlite3.Connection, history: tuple[tuple[str, str], ...]
    ) -> None:
        if (
            db.execute(
                "SELECT 1 FROM operations WHERE operation='recovered' AND state IN ('in_progress','uncertain') LIMIT 1"
            ).fetchone()
            is not None
        ):
            raise ValueError(
                "reconcile pending recovered operations before history import"
            )
        keys = []
        for item in history:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("invalid historical issue")
            keys.append((_digest(item[0]), _issue_key(item[1])))
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate historical issue")
        db.executemany(
            "INSERT INTO issue_reservations VALUES (?,?,NULL) ON CONFLICT(project_sha256,issue_sha256) DO NOTHING",
            keys,
        )
        if (
            db.execute("SELECT count(*) FROM issue_reservations").fetchone()[0]
            > self.config.max_issue_reservations
        ):
            raise CapacityExceeded("issue reservation capacity reached")

    def _check_root(self) -> None:
        if self.root.resolve() != self.root or not self.root.is_dir():
            raise ValueError("private existing directory required")
        mode = self.root.stat()
        if mode.st_uid != os.getuid() or mode.st_mode & 0o077:
            raise ValueError("private existing directory required")

    def _check_files(self) -> None:
        self._check_root()
        for path in (
            self.path,
            Path(str(self.path) + "-journal"),
            Path(str(self.path) + "-wal"),
            Path(str(self.path) + "-shm"),
        ):
            try:
                st = path.lstat()
            except FileNotFoundError:
                if path == self.path:
                    raise ValueError("journal missing") from None
                continue
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or st.st_mode & 0o077
                or st.st_nlink != 1
            ):
                raise ValueError("unsafe journal file")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._check_files()
        db = sqlite3.connect(
            self.path.as_uri() + "?mode=rw",
            uri=True,
            timeout=self.config.busy_timeout_ms / 1000,
            isolation_level=None,
        )
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _claim(
        self,
        *,
        operation_id: str,
        operation: str,
        config_sha256: str,
        request_sha256: str,
        authorized: bool,
        issue_group: IssueGroup | None = None,
    ) -> None:
        _approval(authorized)
        _id(operation_id)
        _digest(config_sha256)
        _digest(request_sha256)
        if operation not in self.config.operations:
            raise PermissionError("operation not allowed by journal policy")
        keys: tuple[tuple[str, str], ...] = ()
        if issue_group is not None:
            if (
                not self.config.deduplicate_issues
                or operation != "recovered"
                or not isinstance(issue_group, IssueGroup)
            ):
                raise PermissionError("issue reservation not enabled for operation")
            keys = issue_group.keys()
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if row is not None:
                if (row["operation"], row["config_sha256"], row["request_sha256"]) != (
                    operation,
                    config_sha256,
                    request_sha256,
                ):
                    raise IdentityConflict(
                        "operation ID already bound to a different request"
                    )
                raise DuplicateOperation("operation already admitted; inspect journal")
            if (
                db.execute("SELECT count(*) FROM operations").fetchone()[0]
                >= self.config.max_records
            ):
                raise CapacityExceeded(
                    "journal capacity reached; no automatic eviction"
                )
            if keys:
                if not self._coverage_complete(db):
                    raise PermissionError(
                        "issue history requires manual reconciliation"
                    )
                for key in keys:
                    if (
                        db.execute(
                            "SELECT 1 FROM issue_reservations WHERE project_sha256=? AND issue_sha256=?",
                            key,
                        ).fetchone()
                        is not None
                    ):
                        raise DuplicateIssue(
                            "issue already reserved; no automatic replay"
                        )
                if (
                    db.execute("SELECT count(*) FROM issue_reservations").fetchone()[0]
                    + len(keys)
                    > self.config.max_issue_reservations
                ):
                    raise CapacityExceeded("issue reservation capacity reached")
            if (
                operation == "recovered"
                and not self.config.deduplicate_issues
                and db.execute("PRAGMA user_version").fetchone()[0] == 2
            ):
                # Conservative: C4 v1 did not distinguish recovered methods in its journal.
                # An unguarded recovered admission invalidates coverage until reviewed.
                db.execute("UPDATE issue_guard_state SET complete=0 WHERE singleton=1")
            now = time.time_ns()
            db.execute(
                "INSERT INTO operations VALUES (?,?,?,?,?,?,?,NULL)",
                (
                    operation_id,
                    operation,
                    config_sha256,
                    request_sha256,
                    "in_progress",
                    now,
                    now,
                ),
            )
            if keys:
                db.executemany(
                    "INSERT INTO issue_reservations VALUES (?,?,?)",
                    [(project, issue, operation_id) for project, issue in keys],
                )

    def issue_status(self, project_sha256: str, issue_id: str) -> dict[str, Any] | None:
        if not self.config.deduplicate_issues:
            raise PermissionError("issue reservation disabled")
        key = (_digest(project_sha256), _issue_key(issue_id))
        with self._transaction() as db:
            row = db.execute(
                """SELECT r.operation_id, o.state
                FROM issue_reservations r LEFT JOIN operations o USING(operation_id)
                WHERE r.project_sha256=? AND r.issue_sha256=?""",
                key,
            ).fetchone()
            if row is None:
                return None
            return {
                "operation_id": row["operation_id"],
                "state": row["state"]
                if row["operation_id"] is not None
                else "historical",
                "retry_allowed": False,
            }

    def _transition(
        self, operation_id: str, old: str, new: str, evidence: str | None = None
    ) -> None:
        _id(operation_id)
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE operations SET state=?,updated_at_ns=?,evidence_sha256=? WHERE operation_id=? AND state=?",
                (new, time.time_ns(), evidence, operation_id, old),
            ).rowcount
            if changed != 1:
                raise ValueError("operation missing or state transition refused")

    def execute(
        self,
        call: Callable[[], T],
        *,
        operation_id: str,
        operation: str,
        config_sha256: str,
        request_sha256: str,
        authorized: bool,
        issue_group: IssueGroup | None = None,
    ) -> T:
        if not callable(call):
            raise ValueError("trusted callback required")
        self._claim(
            operation_id=operation_id,
            operation=operation,
            config_sha256=config_sha256,
            request_sha256=request_sha256,
            authorized=authorized,
            issue_group=issue_group,
        )
        try:
            result = call()
        except BaseException:
            self._transition(operation_id, "in_progress", "uncertain")
            raise
        self._transition(operation_id, "in_progress", "completed")
        return result

    async def execute_async(
        self,
        call: Callable[[], Awaitable[T]],
        *,
        operation_id: str,
        operation: str,
        config_sha256: str,
        request_sha256: str,
        authorized: bool,
    ) -> T:
        if not callable(call):
            raise ValueError("trusted callback required")
        self._claim(
            operation_id=operation_id,
            operation=operation,
            config_sha256=config_sha256,
            request_sha256=request_sha256,
            authorized=authorized,
        )
        try:
            result = await call()
        except BaseException:
            self._transition(operation_id, "in_progress", "uncertain")
            raise
        self._transition(operation_id, "in_progress", "completed")
        return result

    @staticmethod
    def _view(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "retry_allowed": False}

    def status(self, operation_id: str) -> dict[str, Any] | None:
        _id(operation_id)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM operations WHERE operation_id=?", (operation_id,)
            ).fetchone()
            return self._view(row) if row is not None else None

    def pending(self) -> list[dict[str, Any]]:
        with self._transaction() as db:
            return [
                self._view(row)
                for row in db.execute(
                    "SELECT * FROM operations WHERE state IN ('in_progress','uncertain') ORDER BY created_at_ns,operation_id"
                )
            ]

    def mark_interrupted(
        self, operation_id: str, *, authorized: bool, quiescent: bool
    ) -> None:
        _approval(authorized)
        if quiescent is not True:
            raise PermissionError("runner must establish no live execution")
        self._transition(operation_id, "in_progress", "uncertain")

    def reconcile(
        self, operation_id: str, *, outcome: str, evidence_sha256: str, authorized: bool
    ) -> None:
        _approval(authorized)
        _digest(evidence_sha256)
        if outcome not in ("completed", "not_executed"):
            raise ValueError("unsupported reconciliation outcome")
        self._transition(
            operation_id, "uncertain", "reconciled_" + outcome, evidence_sha256
        )


# Explicit C3 adapter. The external trusted runner constructs the identity digest.
# Existing C3 methods remain available for compatibility; only calls routed here are protected.
METHODS = {
    "observe_existing": "measurement",
    "telegram_update": "telegram_control",
    "telegram_notification": "telegram_control",
    "dependencies_live": "dependencies_live",
    "backup_tick": "backup",
    "restore": "backup",
    "audit_dispatch": "independent_audit",
    "audit_accept": "independent_audit",
    "qualify": "qualification_final",
    "refresh_dashboard": "dashboard_auto",
    "recovered_prepare_batch": "recovered",
    "recovered_memory_init": "recovered",
    "recovered_memory_record": "recovered",
}


RECOVERED_WRITES = {
    "recovered_prepare_batch": "parallel",
    "recovered_memory_init": "memory",
    "recovered_memory_record": "memory",
}


class TransactionalOrchestrator:
    def __init__(self, facade: Orchestrator, journal: Journal):
        if not isinstance(facade, Orchestrator) or not isinstance(journal, Journal):
            raise ValueError("trusted facade and journal required")
        status = facade.status()
        if not status["enabled"] or not set(journal.config.operations) <= set(
            status["operations"]
        ):
            raise ValueError("journal policy exceeds facade policy")
        self.facade = facade
        self.journal = journal

    def execute(
        self,
        method: str,
        *args: Any,
        operation_id: str,
        request_sha256: str,
        authorized: bool,
        **kwargs: Any,
    ) -> Any:
        _approval(authorized)
        if not isinstance(method, str) or method not in METHODS:
            raise ValueError("unsupported transactional method")
        if (
            method == "recovered_prepare_batch"
            and self.journal.config.deduplicate_issues
        ):
            return self._prepare_guarded(
                *args,
                operation_id=operation_id,
                request_sha256=request_sha256,
                authorized=authorized,
                **kwargs,
            )
        if method in RECOVERED_WRITES:
            # Refuse disabled features before reserving an operation ID.
            self.facade._recovered(RECOVERED_WRITES[method], authorized)
        if method not in ("audit_accept", "refresh_dashboard"):
            kwargs["authorized"] = True
        return self.journal.execute(
            lambda: getattr(self.facade, method)(*args, **kwargs),
            operation_id=operation_id,
            operation=METHODS[method],
            config_sha256=self.facade.status()["config_sha256"],
            request_sha256=request_sha256,
            authorized=True,
        )

    def _prepare_guarded(
        self,
        source: Path,
        out: Path,
        commit: str,
        batch_id: str,
        issues: list[Issue],
        *,
        project_sha256: str,
        operation_id: str,
        request_sha256: str,
        authorized: bool,
    ) -> dict[str, Any]:
        cfg = self.facade._recovered("parallel", authorized)
        if (
            not isinstance(issues, list)
            or not 1 <= len(issues) <= cfg.max_issues
            or not all(
                isinstance(i, Issue) and len(i.paths) <= cfg.max_paths_per_issue
                for i in issues
            )
        ):
            raise ValueError("invalid guarded issue group")
        snapshot = list(issues)
        group = IssueGroup(project_sha256, tuple(i.issue_id for i in snapshot))
        return self.journal.execute(
            lambda: self.facade.recovered_prepare_batch(
                source, out, commit, batch_id, snapshot, authorized=True
            ),
            operation_id=operation_id,
            operation="recovered",
            config_sha256=self.facade.status()["config_sha256"],
            request_sha256=request_sha256,
            authorized=authorized,
            issue_group=group,
        )

    async def observe_existing_async(
        self,
        *args: Any,
        operation_id: str,
        request_sha256: str,
        authorized: bool,
        **kwargs: Any,
    ) -> Any:
        _approval(authorized)
        return await self.journal.execute_async(
            lambda: self.facade.observe_existing_async(
                *args, authorized=True, **kwargs
            ),
            operation_id=operation_id,
            operation="measurement",
            config_sha256=self.facade.status()["config_sha256"],
            request_sha256=request_sha256,
            authorized=True,
        )
