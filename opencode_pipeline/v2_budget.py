"""Lot 6: durable admission ledger for a trusted, external model gateway.

This is NOT a provider proxy. The gateway must call admit before EACH actual
upstream attempt (including retries, titles and compaction), and must never
forward a denied request. Keep the DB outside agent-accessible worktrees.
"""
from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from opencode_pipeline.operational_limits import setting

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,160}\Z")
ROLES = ("orchestrator", "developer", "auditor")
# Stable aliases, not actual model IDs. The external gateway maps these.
ALIASES = ROLES


class BudgetDenied(RuntimeError):
    pass


def valid_id(value: str) -> bool:
    return isinstance(value, str) and bool(_ID.fullmatch(value))


@dataclass(frozen=True)
class Limits:
    calls: int
    seconds: int
    concurrent: int = 2

    def __post_init__(self) -> None:
        if any(type(x) is not int or x < 1 for x in (self.calls, self.seconds, self.concurrent)):
            raise ValueError("limites entières strictement positives requises")
        if self.concurrent > self.calls or self.calls > setting("v2_budget.max_calls", 10000) or self.seconds > setting("v2_budget.max_seconds", 86400):
            raise ValueError("limites hors périmètre pilote")


class Budget:
    """One immutable run budget; SQLite transactions serialize separate workers.

    An uncertain attempt consumes a slot permanently. An in-flight attempt
    left by a crash blocks capacity until explicit cancellation/confirmation;
    no automatic reclaim or refund. Wall clock is trusted host time.
    """

    def __init__(self, path: Path, run_id: str, limits: Limits, *,
                 clock: Callable[[], float] = time.time):
        if not valid_id(run_id):
            raise ValueError("run ID invalide")
        self.path, self.run_id, self.limits, self.clock = path, run_id, limits, clock
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, calls INTEGER NOT NULL, seconds INTEGER NOT NULL,
                    concurrency INTEGER NOT NULL, start REAL NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS attempts (
                    run TEXT NOT NULL REFERENCES runs(id), id TEXT NOT NULL, role TEXT NOT NULL,
                    model TEXT NOT NULL, started REAL NOT NULL, ended REAL, status TEXT,
                    PRIMARY KEY(run,id));
            """)
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR IGNORE INTO runs(id,calls,seconds,concurrency,start) VALUES(?,?,?,?,?)",
                       (run_id, limits.calls, limits.seconds, limits.concurrent, clock()))
            row = db.execute("SELECT calls,seconds,concurrency FROM runs WHERE id=?", (run_id,)).fetchone()
            if row != (limits.calls, limits.seconds, limits.concurrent):
                raise BudgetDenied("budget existant non modifiable")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def admit(self, request_id: str, role: str, model: str) -> float:
        """Reserve once; return remaining wall seconds for the transport deadline."""
        if not valid_id(request_id) or role not in ROLES or not valid_id(model):
            raise BudgetDenied("identifiants invalides")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            start, cancelled = db.execute("SELECT start,cancelled FROM runs WHERE id=?", (self.run_id,)).fetchone()
            if not isinstance(start, (int, float)) or isinstance(start, bool):
                raise BudgetDenied("horloge du registre invalide")
            now = self.clock()
            remaining = float(start) + self.limits.seconds - now
            if cancelled or now < start or remaining <= 0:
                raise BudgetDenied("run annulé, expiré ou horloge incohérente")
            total, active = db.execute("SELECT COUNT(*),COUNT(CASE WHEN ended IS NULL THEN 1 END) FROM attempts WHERE run=?", (self.run_id,)).fetchone()
            if total >= self.limits.calls or active >= self.limits.concurrent:
                raise BudgetDenied("budget global ou concurrence épuisés")
            try:
                db.execute("INSERT INTO attempts(run,id,role,model,started) VALUES(?,?,?,?,?)",
                           (self.run_id, request_id, role, model, now))
            except sqlite3.IntegrityError as exc:
                raise BudgetDenied("requête déjà réservée; replay interdit") from exc
            return remaining

    def finish(self, request_id: str, status: str) -> None:
        if status not in ("ok", "failed", "cancelled", "uncertain"):
            raise ValueError("statut inconnu")
        with closing(self._connect()) as db, db:
            # An uncertain upstream attempt may still be running; keep active.
            cur = db.execute("UPDATE attempts SET ended=?,status=? WHERE run=? AND id=? AND ended IS NULL",
                             (None if status == "uncertain" else self.clock(), status, self.run_id, request_id))
            if cur.rowcount != 1:
                raise BudgetDenied("tentative absente ou déjà terminée")

    def cancel(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE runs SET cancelled=1 WHERE id=?", (self.run_id,))

    def is_cancelled(self) -> bool:
        with closing(self._connect()) as db:
            row = db.execute("SELECT cancelled FROM runs WHERE id=?", (self.run_id,)).fetchone()
            return bool(row[0])

    def summary(self) -> dict:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            rows = db.execute("SELECT role,model,status,ended FROM attempts WHERE run=?", (self.run_id,)).fetchall()
            cancelled, start = db.execute("SELECT cancelled,start FROM runs WHERE id=?", (self.run_id,)).fetchone()
        now = self.clock()
        return {"calls": len(rows), "active": sum(r[3] is None for r in rows),
                "cancelled": bool(cancelled), "expired": now < start or now >= start + self.limits.seconds,
                "by_role": {role: sum(r[0] == role for r in rows) for role in ROLES},
                "ok_by_role": {role: sum(r[0] == role and r[2] == "ok" for r in rows) for role in ROLES},
                "by_model": {model: sum(r[1] == model for r in rows) for model in sorted({r[1] for r in rows})}}


@dataclass(frozen=True)
class Routes:
    """Explicit, trusted OmniRoute model IDs; no automatic model discovery."""
    orchestrator: tuple[str, ...]
    developer: tuple[str, ...]
    auditor: tuple[str, ...]

    def __post_init__(self) -> None:
        for role in ROLES:
            chain = getattr(self, role)
            if (not isinstance(chain, tuple) or not 1 <= len(chain) <= setting("v2_budget.max_fallback_models", 5)
                    or not all(valid_id(m) for m in chain) or len(set(chain)) != len(chain)):
                raise ValueError(f"route invalide: {role}")

    def select(self, role: str, previous: str | None = None, *, http_status: int | None = None) -> str:
        if role not in ROLES:
            raise BudgetDenied("rôle de routage interdit")
        chain = {"orchestrator": self.orchestrator, "developer": self.developer, "auditor": self.auditor}[role]
        if previous is None and http_status is None:
            return chain[0]
        # Only explicit, trusted HTTP failure statuses. Never retry ambiguous
        # timeouts, lost streams, model text, auth errors or unknown errors.
        if previous not in chain or type(http_status) is not int or http_status not in (402, 404, 429, 503):
            raise BudgetDenied("bascule non autorisée")
        i = chain.index(previous) + 1
        if i >= len(chain):
            raise BudgetDenied("chaîne de secours épuisée")
        return chain[i]


@dataclass(frozen=True)
class Admission:
    model: str
    timeout_seconds: float


def authorize(budget: Budget, routes: Routes, request_id: str, alias: str, *,
              previous: str | None = None, http_status: int | None = None) -> Admission:
    """External gateway contract: authenticate alias and run BEFORE calling.

    The trusted caller obtains status from transport, not request body. Every
    new attempt gets a fresh ID, including fallback; no transparent retries.
    """
    model = routes.select(alias, previous, http_status=http_status)
    return Admission(model, budget.admit(request_id, alias, model))
