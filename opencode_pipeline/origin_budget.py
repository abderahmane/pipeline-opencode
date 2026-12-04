"""V2-L14A foundation: trusted origin and durable, local budget reservations.

No pipeline activation here. Operator must approve limits and establish the
historical baseline before admission can rely on this store. No money or tokens.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterator, Mapping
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
_MAX_BYTES = 16 * 1024 * 1024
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


def _usage(root: dict) -> Usage:
    totals = dict.fromkeys(('test', 'review', 'acceptance', 'technical', 'calls', 'ai_ms', 'reserved_ms', 'pending'), 0)
    for event in root['events'].values():
        kind = event['kind']
        if kind in _INTERNAL or kind == 'technical':
            totals[kind] += 1
        totals['calls'] += 1
        if event['actual_ms'] is None:
            totals['reserved_ms'] += event['reserved_ms']
            totals['pending'] += 1
        else:
            totals['ai_ms'] += event['actual_ms']
    return Usage(**totals, external=len(root['external']))


def _validate(data: object) -> dict:
    if not isinstance(data, dict) or set(data) != {'schema', 'roots'} or type(data['schema']) is not int or data['schema'] != 1:
        raise OriginError('schéma registre inconnu')
    roots = data['roots']
    if not isinstance(roots, dict):
        raise OriginError('registre invalide')
    seen_events: set[str] = set()
    seen_corrections: set[tuple[str, str, str, int]] = set()
    root_identities: set[tuple[str, str, str, int]] = set()
    for key, row in roots.items():
        identity = json.loads(key)
        if not isinstance(identity, list) or len(identity) != 4 or RootKey(*identity).encoded() != key:
            raise OriginError('identité racine invalide')
        root_identities.add((identity[0], identity[1], identity[2], identity[3]))
        if not isinstance(row, dict) or set(row) != {'enrollment', 'external', 'events'}:
            raise OriginError('racine invalide')
        _identifier(row['enrollment'])
        external, events = row['external'], row['events']
        if not isinstance(external, list) or not isinstance(events, dict):
            raise OriginError('événements invalides')
        for iid in external:
            _count(iid, positive=True)
            scope = (identity[0], identity[1], identity[2], iid)
            if iid == identity[3] or scope in seen_corrections:
                raise OriginError('correction dupliquée ou réattribuée')
            seen_corrections.add(scope)
        for event_id, event in events.items():
            if (not isinstance(event, dict) or set(event) != {'kind', 'reserved_ms', 'actual_ms'}
                    or not isinstance(event['kind'], str) or event['kind'] not in _KINDS):
                raise OriginError('événement invalide')
            _identifier(event_id)
            if event_id in seen_events:
                raise OriginError('événement réattribué')
            seen_events.add(event_id)
            _count(event['reserved_ms'], positive=True)
            if event['actual_ms'] is not None:
                _count(event['actual_ms'])
    if root_identities & seen_corrections:
        raise OriginError('une correction ne peut pas devenir une racine')
    return data


class Store:
    """Single-host JSON store; no automatic creation, reset, or crash refund.

    Parent directory must be operator-owned/trusted and on a local filesystem.
    Reservations are durable before use; pending events count against limits.
    Event IDs must be globally unique (run ID + call ordinal).
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / '.pipeline-origin-budget.json'
        self.lock = directory / '.pipeline-origin-budget.lock'

    @contextmanager
    def _locked(self) -> Iterator[None]:
        if not self.directory.is_dir() or self.directory.is_symlink():
            raise OriginError('répertoire registre invalide')
        fd = os.open(self.lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OriginError('verrou invalide')
            deadline = time.monotonic() + 2
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise OriginError('registre occupé') from exc
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)

    def _load(self) -> dict:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise OriginError('registre non régulier')
                raw = stream.read(_MAX_BYTES + 1)
            if len(raw) > _MAX_BYTES:
                raise OriginError('registre trop volumineux')
            return _validate(json.loads(raw, object_pairs_hook=_decode_unique))
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise OriginError('registre absent ou non fiable') from exc

    def _save(self, data: dict) -> None:
        _validate(data)
        raw = json.dumps(data, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if len(raw) > _MAX_BYTES:
            raise OriginError('registre trop volumineux')
        fd, temp = tempfile.mkstemp(prefix='.origin-budget-', dir=self.directory)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
            parent = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def initialize(self) -> None:
        """Explicit operator bootstrap only; never from a missing-store fallback."""
        with self._locked():
            if os.path.lexists(self.path):
                raise OriginError('registre déjà présent')
            self._save({'schema': 1, 'roots': {}})

    def enroll(self, root: RootKey, evidence: str) -> None:
        """Only after an operator establishes a zero historical baseline."""
        _identifier(evidence)
        with self._locked():
            data = self._load()
            key = root.encoded()
            if key in data['roots']:
                raise OriginError('racine déjà inscrite')
            data['roots'][key] = {'enrollment': evidence, 'external': [], 'events': {}}
            self._save(data)

    @staticmethod
    def _row(data: dict, root: RootKey) -> dict:
        row = data['roots'].get(root.encoded())
        if not isinstance(row, dict):
            raise OriginError('racine sans historique attesté')
        return row

    def usage(self, root: RootKey) -> Usage:
        with self._locked():
            return _usage(self._row(self._load(), root))

    def observation_usage(self, root: RootKey, observation_id: str) -> Usage:
        """Read one observation, without creating or replaying any budget events."""
        _identifier(observation_id)
        prefix = observation_id + ':'
        with self._locked():
            row = self._row(self._load(), root)
            selected = {key: event for key, event in row['events'].items()
                        if key.startswith(prefix) and key[len(prefix):].isdecimal()}
            return _usage({'external': [], 'events': selected})

    def reserve(self, origin: Origin, event_id: str, kind: str, duration_ms: int,
                limits: Limits, *, mode: str) -> Decision:
        """Atomic check + reservation. Duplicate is NEVER permission to execute again."""
        _identifier(event_id)
        _count(duration_ms, positive=True)
        if kind not in _KINDS or mode not in {'log', 'enforce'}:
            raise OriginError('mode ou catégorie invalide')
        chain = origin.chain
        if not 1 <= len(chain) <= 3 or chain[0] != origin.root.iid or len(set(chain)) != len(chain):
            raise OriginError('chaîne invalide')
        for iid in chain:
            _count(iid, positive=True)
        with self._locked():
            data = self._load()
            row = self._row(data, origin.root)
            for key, other in data['roots'].items():
                if event_id in other['events']:
                    if key != origin.root.encoded() or other['events'][event_id]['kind'] != kind or other['events'][event_id]['reserved_ms'] != duration_ms:
                        raise OriginError('identité événement incohérente')
                    return Decision(False, (), duplicate=True)
            used = _usage(row)
            external = sorted(set(row['external']) | set(chain[1:]))
            projected = {
                'internal': used.internal + int(kind in _INTERNAL),
                'external': len(external),
                'technical': used.technical + int(kind == 'technical'),
                'ai_ms': used.ai_ms + used.reserved_ms + duration_ms,
            }
            exceeded = tuple(k for k, v in projected.items() if v > asdict(limits)[k])
            row['external'] = external
            _validate(data)
            if exceeded and mode == 'enforce':
                return Decision(False, exceeded)
            row['events'][event_id] = {'kind': kind, 'reserved_ms': duration_ms, 'actual_ms': None}
            self._save(data)
            return Decision(True, exceeded)

    def settle(self, root: RootKey, event_id: str, actual_ms: int) -> None:
        """Idempotent settlement; conflicting replay is an error, not a refund."""
        _count(actual_ms)
        with self._locked():
            data = self._load()
            row = self._row(data, root)
            event = row['events'].get(event_id)
            if event is None:
                raise OriginError('réservation inconnue')
            if event['actual_ms'] is not None:
                if event['actual_ms'] != actual_ms:
                    raise OriginError('mesure contradictoire')
                return
            event['actual_ms'] = actual_ms
            self._save(data)
