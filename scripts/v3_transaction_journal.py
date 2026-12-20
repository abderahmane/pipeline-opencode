"""Durable at-most-once admission for trusted C3 runner callbacks.

An external effect and a local commit cannot be atomic. Uncertain operations
are never automatically replayed. A trusted runner must supply stable IDs.
"""

from __future__ import annotations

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

from scripts.v3_orchestrator import OPERATIONS, Orchestrator

T = TypeVar("T")


class DuplicateOperation(RuntimeError):
    pass


class IdentityConflict(DuplicateOperation):
    pass


class CapacityExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    operations: tuple[str, ...] = ()
    max_records: int = 100_000
    busy_timeout_ms: int = 5_000

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.operations) is not tuple
            or any(type(n) is not str or n not in OPERATIONS for n in self.operations)
            or len(set(self.operations)) != len(self.operations)
            or (not self.enabled and self.operations)
        ):
            raise ValueError("invalid journal policy")
        for key in ("max_records", "busy_timeout_ms"):
            if type(getattr(self, key)) is not int or getattr(self, key) <= 0:
                raise ValueError(key)
        if self.busy_timeout_ms > 2_147_483_647:
            raise ValueError("SQLite busy timeout out of range")

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> Config:
        if not isinstance(value, dict) or set(value) - {
            "enabled",
            "operations",
            "max_records",
            "busy_timeout_ms",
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


class Journal:
    def __init__(self, root: Path, config: Config, *, create: bool = False):
        if not isinstance(config, Config) or not config.enabled:
            raise PermissionError("transaction journal disabled")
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
            if version not in (0, 1):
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
    ) -> None:
        _approval(authorized)
        _id(operation_id)
        _digest(config_sha256)
        _digest(request_sha256)
        if operation not in self.config.operations:
            raise PermissionError("operation not allowed by journal policy")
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
