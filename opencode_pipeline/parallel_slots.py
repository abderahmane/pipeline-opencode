"""V2-L13 host-owned durable reservations, not a distributed lock.

Only the trusted controller may access the directory. No production integration
and no automatic expiry: a crash cannot refund an unverified attempt.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


class SlotError(RuntimeError):
    pass


def _identifier(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', value):
        raise SlotError('identifiant invalide')


@dataclass(frozen=True)
class SlotPolicy:
    tracker: str
    repos: tuple[str, ...]
    max_runs: int = 1
    max_attempts: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.tracker, str) or not self.tracker or len(self.tracker) > 512:
            raise SlotError('tracker invalide')
        for repo in self.repos:
            _identifier(repo)
        if not self.repos or len({r.casefold() for r in self.repos}) != len(self.repos):
            raise SlotError('dépôts ambigus')
        if type(self.max_runs) is not int or not 1 <= self.max_runs <= 2:
            raise SlotError('plafond de runs invalide')
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 32:
            raise SlotError('plafond de tentatives invalide')

    def encoded(self) -> str:
        return json.dumps([self.tracker, sorted(self.repos), self.max_runs, self.max_attempts])


@dataclass(frozen=True)
class Lease:
    run_id: str
    repo: str
    iid: int


@dataclass(frozen=True)
class Attempt:
    run_id: str
    attempt_id: str


class Slots:
    """Transactions SQLite on one trusted local disk; explicit bootstrap only."""

    def __init__(self, directory: Path, policy: SlotPolicy) -> None:
        self.directory = directory
        self.path = directory / 'parallel-slots.sqlite3'
        self.policy = policy

    def _check_directory(self) -> None:
        if not self.directory.is_absolute() or self.directory.resolve() != self.directory:
            raise SlotError('répertoire non canonique')
        info = self.directory.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SlotError('répertoire privé requis')

    def _check_file(self) -> None:
        for suffix in ('', '-journal', '-wal', '-shm'):
            path = self.path.with_name(self.path.name + suffix)
            try:
                info = path.lstat()
            except FileNotFoundError:
                # SQLite may remove a transient sidecar during another commit.
                # The registry itself must always exist; unsafe entries still fail.
                if not suffix:
                    raise
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise SlotError('registre ou journal non fiable')

    @contextmanager
    def _transaction(self, *, initial: bool = False) -> Iterator[sqlite3.Connection]:
        self._check_directory()
        self._check_file()
        conn = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=2, isolation_level=None)
        try:
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('BEGIN IMMEDIATE')
            if not initial:
                if conn.execute('SELECT policy FROM meta').fetchall() != [(self.policy.encoded(),)]:
                    raise SlotError('politique incompatible')
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        self._check_directory()
        fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with self._transaction(initial=True) as conn:
            conn.execute('CREATE TABLE meta (policy TEXT NOT NULL)')
            conn.execute('INSERT INTO meta VALUES (?)', (self.policy.encoded(),))
            conn.execute("CREATE TABLE runs (id TEXT PRIMARY KEY, repo TEXT NOT NULL, iid INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','done')))")
            conn.execute("CREATE UNIQUE INDEX active_repo ON runs(repo) WHERE state='active'")
            conn.execute("CREATE UNIQUE INDEX active_issue ON runs(iid) WHERE state='active'")
            conn.execute("CREATE TABLE attempts (ticket INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, run TEXT NOT NULL REFERENCES runs(id), state TEXT NOT NULL CHECK(state IN ('queued','active','done','cancelled')))")
        parent = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)

    def claim(self, lease: Lease) -> str:
        _identifier(lease.run_id)
        if lease.repo not in self.policy.repos or type(lease.iid) is not int or not 0 < lease.iid < 2**63:
            raise SlotError('issue ou dépôt invalide')
        with self._transaction() as conn:
            old = conn.execute('SELECT repo,iid FROM runs WHERE id=?', (lease.run_id,)).fetchone()
            if old is not None:
                if old != (lease.repo, lease.iid):
                    raise SlotError('identité de run modifiée')
                return 'duplicate'
            active = conn.execute("SELECT repo,iid FROM runs WHERE state='active'").fetchall()
            if any(repo == lease.repo or iid == lease.iid for repo, iid in active):
                return 'busy'
            if len(active) >= self.policy.max_runs:
                return 'deferred'
            conn.execute("INSERT INTO runs VALUES (?,?,?,'active')", (lease.run_id, lease.repo, lease.iid))
            return 'granted'

    def request(self, attempt: Attempt) -> str:
        """Nonblocking FIFO; only a new 'granted' response authorizes an attempt."""
        _identifier(attempt.run_id)
        _identifier(attempt.attempt_id)
        with self._transaction() as conn:
            if conn.execute('SELECT state FROM runs WHERE id=?', (attempt.run_id,)).fetchone() != ('active',):
                raise SlotError('run sans réservation active')
            old = conn.execute('SELECT run,state FROM attempts WHERE id=?', (attempt.attempt_id,)).fetchone()
            if old is not None:
                if old[0] != attempt.run_id:
                    raise SlotError('tentative réattribuée')
                if old[1] != 'queued':
                    return 'duplicate'
            else:
                if conn.execute("SELECT count(*) FROM attempts WHERE state='queued'").fetchone()[0] >= 256:
                    return 'deferred'
                conn.execute("INSERT INTO attempts(id,run,state) VALUES (?,?,'queued')", (attempt.attempt_id, attempt.run_id))
            first = conn.execute("SELECT id FROM attempts WHERE state='queued' ORDER BY ticket LIMIT 1").fetchone()
            active = conn.execute("SELECT count(*) FROM attempts WHERE state='active'").fetchone()[0]
            if first != (attempt.attempt_id,) or active >= self.policy.max_attempts:
                return 'queued'
            conn.execute("UPDATE attempts SET state='active' WHERE id=?", (attempt.attempt_id,))
            return 'granted'

    def request_pair(self, pair: tuple[Attempt, Attempt]) -> None:
        """All or nothing for ECC. Never leapfrog an existing FIFO waiter."""
        first, second = pair
        if first.run_id != second.run_id or first.attempt_id == second.attempt_id:
            raise SlotError('paire invalide')
        _identifier(first.run_id)
        for attempt in pair:
            _identifier(attempt.attempt_id)
        with self._transaction() as conn:
            if conn.execute('SELECT state FROM runs WHERE id=?', (first.run_id,)).fetchone() != ('active',):
                raise SlotError('run sans réservation active')
            if conn.execute("SELECT 1 FROM attempts WHERE state='queued' LIMIT 1").fetchone():
                raise SlotError('file FIFO non vide')
            active = conn.execute("SELECT count(*) FROM attempts WHERE state='active'").fetchone()[0]
            if active + 2 > self.policy.max_attempts:
                raise SlotError('capacité insuffisante pour la paire')
            for attempt in pair:
                if conn.execute('SELECT 1 FROM attempts WHERE id=?', (attempt.attempt_id,)).fetchone():
                    raise SlotError('tentative déjà enregistrée')
                conn.execute("INSERT INTO attempts(id,run,state) VALUES (?,?,'active')", (attempt.attempt_id, attempt.run_id))

    def cancel_queued(self, attempt: Attempt) -> None:
        with self._transaction() as conn:
            changed = conn.execute("UPDATE attempts SET state='cancelled' WHERE id=? AND run=? AND state='queued'", (attempt.attempt_id, attempt.run_id)).rowcount
            if changed != 1:
                raise SlotError('seule une demande non lancée peut être annulée')

    def finish_attempt(self, attempt: Attempt, verified_stopped: Callable[[Attempt], bool]) -> None:
        # Host callback only; no worker receipt or TTL can refund a token.
        with self._transaction() as conn:
            row = conn.execute('SELECT run,state FROM attempts WHERE id=?', (attempt.attempt_id,)).fetchone()
            if row != (attempt.run_id, 'active'):
                raise SlotError('tentative active introuvable')
            if verified_stopped(attempt) is not True:
                raise SlotError('terminaison non prouvée ; jeton conservé')
            conn.execute("UPDATE attempts SET state='done' WHERE id=?", (attempt.attempt_id,))

    def finish_run(self, lease: Lease, verified_stopped: Callable[[Lease], bool]) -> None:
        with self._transaction() as conn:
            row = conn.execute('SELECT repo,iid,state FROM runs WHERE id=?', (lease.run_id,)).fetchone()
            if row != (lease.repo, lease.iid, 'active'):
                raise SlotError('run actif introuvable')
            if conn.execute("SELECT 1 FROM attempts WHERE run=? AND state IN ('active','queued') LIMIT 1", (lease.run_id,)).fetchone():
                raise SlotError('tentatives non soldées')
            if verified_stopped(lease) is not True:
                raise SlotError('terminaison non prouvée ; slot conservé')
            conn.execute("UPDATE runs SET state='done' WHERE id=?", (lease.run_id,))

    def active_inventory(self) -> list[dict]:
        """Read-only operator inventory, including queued and active tickets."""
        with self._transaction() as conn:
            return [{'run_id': run, 'repo': repo, 'iid': iid,
                     'attempts': [{'attempt_id': ident, 'state': state} for ident, state in conn.execute(
                         "SELECT id,state FROM attempts WHERE run=? AND state IN ('active','queued') ORDER BY ticket", (run,))]}
                    for run, repo, iid in conn.execute("SELECT id,repo,iid FROM runs WHERE state='active' ORDER BY id")]

    def reconcile_run(self, lease: Lease, *, actor: str, reason: str,
                      revoke_and_verify: Callable[[Lease, tuple[Attempt, ...]], bool]) -> None:
        """Explicit host reconciliation; no TTL, worker claims or CLI proof flag.

        The trusted verifier MUST revoke all dispatch capability, stop the
        supervisor and all descendants, and prove the entire run boundary empty.
        Invoke only under operator maintenance isolation. Any failure rolls back.
        """
        _identifier(actor)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or any(ord(c) < 32 for c in reason):
            raise SlotError('motif opérateur invalide')
        with self._transaction() as conn:
            if conn.execute('SELECT repo,iid,state FROM runs WHERE id=?', (lease.run_id,)).fetchone() != (lease.repo, lease.iid, 'active'):
                raise SlotError('run actif introuvable')
            rows = conn.execute("SELECT id,state FROM attempts WHERE run=? AND state IN ('queued','active') ORDER BY ticket", (lease.run_id,)).fetchall()
            attempts = tuple(Attempt(lease.run_id, ident) for ident, state in rows if state == 'active')
            if revoke_and_verify(lease, attempts) is not True:
                raise SlotError('terminaison non prouvée ; réservations conservées')
            # Explicit operator schema addition supports earlier candidate registries.
            conn.execute('CREATE TABLE IF NOT EXISTS reconciliation (seq INTEGER PRIMARY KEY, run TEXT NOT NULL REFERENCES runs(id), actor TEXT NOT NULL, reason TEXT NOT NULL, tickets TEXT NOT NULL, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
            conn.execute('INSERT INTO reconciliation(run,actor,reason,tickets) VALUES (?,?,?,?)', (lease.run_id, actor, reason, json.dumps(rows)))
            conn.execute("UPDATE attempts SET state=CASE WHEN state='active' THEN 'done' ELSE 'cancelled' END WHERE run=? AND state IN ('active','queued')", (lease.run_id,))
            conn.execute("UPDATE runs SET state='done' WHERE id=?", (lease.run_id,))

    def reconciliation_log(self) -> list[tuple[str, ...]]:
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reconciliation'").fetchone() is None:
                return []
            return [tuple(str(value) for value in row) for row in conn.execute('SELECT run,actor,reason,tickets,at FROM reconciliation ORDER BY seq')]

    def counts(self) -> tuple[int, int, int]:
        with self._transaction() as conn:
            runs = conn.execute("SELECT count(*) FROM runs WHERE state='active'").fetchone()[0]
            attempts = conn.execute("SELECT count(*) FROM attempts WHERE state='active'").fetchone()[0]
            queued = conn.execute("SELECT count(*) FROM attempts WHERE state='queued'").fetchone()[0]
            return int(runs), int(attempts), int(queued)
