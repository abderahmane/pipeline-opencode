"""V2-L14A foundation: trusted origin and durable, local budget reservations.

No pipeline activation here. Operator must approve limits and establish the
historical baseline before admission can rely on this store. No money or tokens.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from .issue_trust import is_allowed_user, parse_allowlist, provenance_problem

_ID = re.compile(r'[A-Za-z0-9_.:/@-]{1,200}\Z')
_BRANCH = r'[A-Za-z0-9][A-Za-z0-9_./-]{0,199}'
_TITLE = re.compile(r'Correction ([12])/2 : retours code review — .+')
_HEADER = re.compile(
    rf'Issue de correction automatique créée après le refus de la MR ![1-9][0-9]* dans `({_BRANCH})`\. '
    r'Issue d’origine : #([1-9][0-9]*)\.'
)
_MAX_COUNTER = 10**12
_KINDS = frozenset({'dev', 'test', 'review', 'acceptance', 'technical', 'other'})
_INTERNAL = frozenset({'test', 'review', 'acceptance'})


class OriginError(ValueError):
    """Fixed diagnostic (no remote text or credentials)."""


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise OriginError('identifiant invalide')
    return value


def _count(value: object, *, positive: bool = False) -> int:
    if type(value) is not int or not int(positive) <= value <= _MAX_COUNTER:
        raise OriginError('compteur invalide')
    return value


@dataclass(frozen=True)
class RootKey:
    forge: str
    instance: str
    project: str
    iid: int

    def __post_init__(self) -> None:
        for value in (self.forge, self.instance, self.project):
            _identifier(value)
        _count(self.iid, positive=True)

    def encoded(self) -> str:
        return json.dumps([self.forge, self.instance, self.project, self.iid], separators=(',', ':'))


@dataclass(frozen=True)
class Origin:
    root: RootKey
    chain: tuple[int, ...]  # root first, then the correction IIDs


class Reader(Protocol):
    def get_issue(self, project: str, iid: int) -> dict | None: ...
    def list_label_events(self, project: str, iid: int) -> list[dict]: ...
    def list_system_notes(self, project: str, iid: int) -> list[dict]: ...
    def current_username(self) -> str: ...


def _correction(issue: Mapping) -> tuple[int, int] | None:
    title, body = issue.get('title'), issue.get('description')
    if not isinstance(title, str) or not isinstance(body, str) or len(body) > 2_000_000:
        raise OriginError('texte illisible')
    lines = body.replace('\r\n', '\n').split('\n')
    match = _TITLE.fullmatch(title)
    if not match:
        if (re.match(r'^\s*correction\s+[0-9]', title, re.I)
                or any('Issue de correction automatique créée après le refus' in line for line in lines[:8])):
            raise OriginError('correction ambiguë')
        return None
    if len(lines) < 5 or lines[1:4] != ['', '## Description', '']:
        raise OriginError('en-tête n8n invalide')
    branch = re.fullmatch(rf'Branche de départ : ({_BRANCH})', lines[0])
    header = _HEADER.fullmatch(lines[4])
    if not branch or not header or branch[1] != header[1]:
        raise OriginError('parent n8n invalide')
    # The original request is copied by n8n; its nested headers are NOT parents.
    return int(match[1]), _count(int(header[2]), positive=True)


def resolve_origin(reader: Reader, instance: str, project: str, iid: int,
                   authors: tuple[str, ...]) -> Origin:
    """Resolve using the actual V14 header and trusted GitLab history on every link."""
    names, ids = parse_allowlist(authors)
    if not names and not ids:
        raise OriginError('liste auteurs vide')
    current = reader.current_username()
    if current:
        names = names | {current.lower()}
    visited: list[int] = []
    expected: int | None = None
    project_id: int | None = None
    child_repos: set[str] = set()
    while True:
        _count(iid, positive=True)
        if iid in visited or len(visited) >= 3:
            raise OriginError('cycle ou profondeur excessive')
        issue = reader.get_issue(project, iid)
        if not issue or type(issue.get('iid')) is not int or issue['iid'] != iid:
            raise OriginError('issue introuvable ou identité incohérente')
        pid = _count(issue.get('project_id'), positive=True)
        if project_id is None:
            project_id = pid
        if pid != project_id or (project.isdecimal() and pid != int(project)):
            raise OriginError('projet incohérent')
        author = issue.get('author')
        if not isinstance(author, dict) or not is_allowed_user(author, names, ids):
            raise OriginError('auteur non autorisé')
        if author.get('state', 'active') != 'active':
            raise OriginError('auteur inactif')
        events = reader.list_label_events(project, iid)
        notes = reader.list_system_notes(project, iid)
        if not isinstance(events, list) or not isinstance(notes, list):
            raise OriginError('historique illisible')
        if provenance_problem(events, notes, names, ids):
            raise OriginError('provenance non autorisée')
        labels = issue.get('labels')
        if not isinstance(labels, list) or any(not isinstance(x, str) for x in labels):
            raise OriginError('labels invalides')
        repos = {x[6:] for x in labels if x.startswith('repo::')}
        if not child_repos.issubset(repos):
            raise OriginError('dépôt du parent incohérent')
        visited.append(iid)
        correction = _correction(issue)
        if correction is None:
            if expected not in (None, 0):
                raise OriginError('génération incohérente')
            # Canonical numeric project ID, independent of path aliases.
            return Origin(RootKey('gitlab', instance, str(pid), iid), tuple(reversed(visited)))
        generation, parent = correction
        if (expected is not None and generation != expected) or len(repos) != 1:
            raise OriginError('génération ou dépôt incohérent')
        expected = generation - 1
        iid, child_repos = parent, repos


@dataclass(frozen=True)
class Limits:
    internal: int
    external: int
    technical: int
    ai_ms: int

    def __post_init__(self) -> None:
        for value in (self.internal, self.external, self.technical, self.ai_ms):
            _count(value, positive=True)


@dataclass(frozen=True)
class Usage:
    test: int = 0
    review: int = 0
    acceptance: int = 0
    technical: int = 0
    external: int = 0
    calls: int = 0
    ai_ms: int = 0
    reserved_ms: int = 0
    pending: int = 0

    @property
    def internal(self) -> int:
        return self.test + self.review + self.acceptance


@dataclass(frozen=True)
class Decision:
    allowed: bool
    exceeded: tuple[str, ...]
    duplicate: bool = False


def _decode_unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise OriginError('clé JSON dupliquée')
        result[key] = value
    return result


class Store:
    """Normalized SQLite ledger on a private, trusted local filesystem.

    A legacy JSON ledger is never silently replaced. Event identities and root
    membership survive resets. Only the host may attest an orphan's cleanup.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / '.pipeline-origin-budget.sqlite3'
        self.legacy = directory / '.pipeline-origin-budget.json'

    def _check(self, *, initial: bool = False) -> None:
        info = self.directory.stat()
        if (not self.directory.is_absolute() or self.directory.resolve() != self.directory
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise OriginError('répertoire registre non privé')
        if os.path.lexists(self.legacy):
            raise OriginError('ancien registre JSON présent : migration explicite requise')
        for suffix in ('', '-journal', '-wal', '-shm'):
            path = self.path.with_name(self.path.name + suffix)
            if (suffix or initial) and not os.path.lexists(path):
                continue
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise OriginError('registre ou journal non fiable')

    @contextmanager
    def _transaction(self, *, initial: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            self._check()
            conn = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=2, isolation_level=None)
            try:
                conn.execute('PRAGMA foreign_keys=ON')
                conn.execute('PRAGMA synchronous=FULL')
                conn.execute('BEGIN IMMEDIATE')
                if not initial and conn.execute('SELECT schema_version FROM meta').fetchall() != [(1,)]:
                    raise OriginError('schéma registre inconnu')
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()
        except (OSError, sqlite3.Error) as exc:
            raise OriginError('registre absent, occupé ou non fiable') from exc

    def initialize(self) -> None:
        try:
            self._check(initial=True)
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        except OSError as exc:
            raise OriginError('initialisation refusée') from exc
        with self._transaction(initial=True) as conn:
            conn.execute('CREATE TABLE meta (schema_version INTEGER NOT NULL)')
            conn.execute('INSERT INTO meta VALUES (1)')
            conn.execute('CREATE TABLE roots (key TEXT PRIMARY KEY, enrollment TEXT NOT NULL, epoch INTEGER NOT NULL DEFAULT 0)')
            conn.execute('CREATE TABLE members (identity TEXT PRIMARY KEY, root TEXT NOT NULL REFERENCES roots(key), iid INTEGER NOT NULL, epoch INTEGER NOT NULL)')
            conn.execute('CREATE INDEX member_root ON members(root,epoch)')
            conn.execute("CREATE TABLE events (id TEXT PRIMARY KEY, root TEXT NOT NULL REFERENCES roots(key), epoch INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('dev','test','review','acceptance','technical','other')), reserved_ms INTEGER NOT NULL CHECK(reserved_ms>0), actual_ms INTEGER CHECK(actual_ms>=0))")
            conn.execute('CREATE INDEX event_root ON events(root,epoch)')
            conn.execute('CREATE TABLE audit (seq INTEGER PRIMARY KEY, root TEXT NOT NULL REFERENCES roots(key), action TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL, detail TEXT NOT NULL, at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
        parent = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)

    @staticmethod
    def _epoch(conn: sqlite3.Connection, root: RootKey) -> int:
        row = conn.execute('SELECT epoch FROM roots WHERE key=?', (root.encoded(),)).fetchone()
        if row is None:
            raise OriginError('racine sans historique attesté')
        return _count(row[0])

    @staticmethod
    def _audit(conn: sqlite3.Connection, root: RootKey, action: str, actor: str, reason: str, detail: str) -> None:
        _identifier(actor)
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or any(ord(c) < 32 for c in reason):
            raise OriginError('motif opérateur invalide')
        conn.execute('INSERT INTO audit(root,action,actor,reason,detail) VALUES (?,?,?,?,?)',
                     (root.encoded(), action, actor, reason, detail))

    def enroll(self, root: RootKey, evidence: str, *, actor: str = 'operator') -> None:
        _identifier(evidence)
        with self._transaction() as conn:
            key = root.encoded()
            conn.execute('INSERT INTO roots(key,enrollment) VALUES (?,?)', (key, evidence))
            conn.execute('INSERT INTO members VALUES (?,?,?,0)', (key, key, root.iid))
            self._audit(conn, root, 'enroll', actor, evidence, '')

    @staticmethod
    def _usage(conn: sqlite3.Connection, root: RootKey, epoch: int | None, observation: str | None = None) -> Usage:
        where = 'root=?'
        args: list[str | int] = [root.encoded()]
        if epoch is not None:
            where += ' AND epoch=?'
            args.append(epoch)
        if observation is not None:
            # Exact prefix and decimal ordinal, no wildcard or SQL interpolation.
            where += " AND substr(id,1,?)=? AND substr(id,? )<>'' AND substr(id,?) NOT GLOB '*[^0-9]*'"
            prefix = observation + ':'
            args.extend([len(prefix), prefix, len(prefix)+1, len(prefix)+1])
        totals: dict[str, int] = dict.fromkeys(('test', 'review', 'acceptance', 'technical', 'calls', 'ai_ms', 'reserved_ms', 'pending'), 0)
        for kind, calls, used, reserved, pending in conn.execute(
                'SELECT kind,count(*),coalesce(sum(actual_ms),0),coalesce(sum(CASE WHEN actual_ms IS NULL THEN reserved_ms ELSE 0 END),0),sum(actual_ms IS NULL) FROM events WHERE ' + where + ' GROUP BY kind', args):
            if kind in _INTERNAL or kind == 'technical':
                totals[kind] += calls
            totals['calls'] += calls
            totals['ai_ms'] += used
            totals['reserved_ms'] += reserved
            totals['pending'] += pending
        external = 0 if epoch is None else int(conn.execute('SELECT count(*) FROM members WHERE root=? AND epoch=? AND identity<>root', (root.encoded(), epoch)).fetchone()[0])
        return Usage(**totals, external=external)

    def usage(self, root: RootKey) -> Usage:
        with self._transaction() as conn:
            return self._usage(conn, root, self._epoch(conn, root))

    def observation_usage(self, root: RootKey, observation_id: str) -> Usage:
        _identifier(observation_id)
        with self._transaction() as conn:
            self._epoch(conn, root)
            return self._usage(conn, root, None, observation_id)

    def reserve(self, origin: Origin, event_id: str, kind: str, duration_ms: int,
                limits: Limits, *, mode: str) -> Decision:
        _identifier(event_id)
        _count(duration_ms, positive=True)
        if kind not in _KINDS or mode not in {'log', 'enforce'}:
            raise OriginError('mode ou catégorie invalide')
        chain = origin.chain
        if not 1 <= len(chain) <= 3 or chain[0] != origin.root.iid or len(set(chain)) != len(chain):
            raise OriginError('chaîne invalide')
        for iid in chain:
            _count(iid, positive=True)
        root = origin.root
        key = root.encoded()
        with self._transaction() as conn:
            epoch = self._epoch(conn, root)
            old = conn.execute('SELECT root,kind,reserved_ms FROM events WHERE id=?', (event_id,)).fetchone()
            if old is not None:
                if old != (key, kind, duration_ms):
                    raise OriginError('identité événement incohérente')
                return Decision(False, (), duplicate=True)
            members = [(RootKey(root.forge, root.instance, root.project, iid).encoded(), iid) for iid in chain[1:]]
            new = 0
            for ident, _ in members:
                row = conn.execute('SELECT root,epoch FROM members WHERE identity=?', (ident,)).fetchone()
                if row is not None and row[0] != key:
                    raise OriginError('correction réattribuée')
                if row is None or row[1] != epoch:
                    new += 1
            used = self._usage(conn, root, epoch)
            projected = {'internal': used.internal + int(kind in _INTERNAL), 'external': used.external + new,
                         'technical': used.technical + int(kind == 'technical'),
                         'ai_ms': used.ai_ms + used.reserved_ms + duration_ms}
            exceeded = tuple(k for k, v in projected.items() if v > asdict(limits)[k])
            if exceeded and mode == 'enforce':
                return Decision(False, exceeded)
            for ident, iid in members:
                conn.execute('INSERT INTO members VALUES (?,?,?,?) ON CONFLICT(identity) DO UPDATE SET epoch=excluded.epoch', (ident, key, iid, epoch))
            conn.execute('INSERT INTO events VALUES (?,?,?,?,?,NULL)', (event_id, key, epoch, kind, duration_ms))
            return Decision(True, exceeded)

    def settle(self, root: RootKey, event_id: str, actual_ms: int) -> None:
        _count(actual_ms)
        with self._transaction() as conn:
            row = conn.execute('SELECT actual_ms FROM events WHERE root=? AND id=?', (root.encoded(), event_id)).fetchone()
            if row is None:
                raise OriginError('réservation inconnue')
            if row[0] is not None and row[0] != actual_ms:
                raise OriginError('mesure contradictoire')
            conn.execute('UPDATE events SET actual_ms=? WHERE root=? AND id=?', (actual_ms, root.encoded(), event_id))

    def pending(self, root: RootKey) -> list[tuple[str, int]]:
        with self._transaction() as conn:
            self._epoch(conn, root)
            return [(str(event), int(ms)) for event, ms in conn.execute('SELECT id,reserved_ms FROM events WHERE root=? AND actual_ms IS NULL ORDER BY id', (root.encoded(),))]

    def reconcile(self, root: RootKey, event_id: str, *, actor: str, reason: str,
                  verified_stopped: Callable[[RootKey, str], bool], observed_ms: int | None = None) -> None:
        """Host API only: no CLI boolean can stand in for independent proof."""
        with self._transaction() as conn:
            row = conn.execute('SELECT reserved_ms,actual_ms FROM events WHERE root=? AND id=?', (root.encoded(), event_id)).fetchone()
            if row is None or row[1] is not None or verified_stopped(root, event_id) is not True:
                raise OriginError('réservation orpheline non prouvée')
            actual = _count(row[0] if observed_ms is None else observed_ms)
            self._audit(conn, root, 'reconcile', actor, reason, json.dumps([event_id, actual]))
            conn.execute('UPDATE events SET actual_ms=? WHERE root=? AND id=?', (actual, root.encoded(), event_id))

    def reset(self, root: RootKey, *, actor: str, reason: str) -> None:
        """Explicit baseline change, preserving all historical event IDs."""
        with self._transaction() as conn:
            epoch = self._epoch(conn, root)
            usage = self._usage(conn, root, epoch)
            if usage.pending:
                raise OriginError('réservations non soldées')
            self._audit(conn, root, 'reset', actor, reason, json.dumps(asdict(usage)))
            conn.execute('UPDATE roots SET epoch=? WHERE key=?', (epoch+1, root.encoded()))

    def audit(self, root: RootKey) -> list[tuple[str, ...]]:
        with self._transaction() as conn:
            self._epoch(conn, root)
            return [tuple(str(value) for value in row) for row in conn.execute('SELECT action,actor,reason,detail,at FROM audit WHERE root=? ORDER BY seq', (root.encoded(),))]
