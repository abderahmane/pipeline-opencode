"""Opt-in V1 observation at the actual OpenCode attempt boundary.

Never enroll or rebuild missing history implicitly. In log mode errors are
visible gaps, not a reason to change the execution or publish decisions.
"""
from __future__ import annotations

import logging
import math
import os
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from .origin_budget import (
    Limits,
    Origin,
    OriginError,
    Reader,
    Store,
    _identifier,
    resolve_origin,
)

if TYPE_CHECKING:
    from .config import Config

logger = logging.getLogger(__name__)
P = ParamSpec('P')
T = TypeVar('T')
_KIND: ContextVar[str] = ContextVar('origin_attempt_kind', default='other')


@dataclass
class Observation:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    trusted_replay: bool = False
    origin: Origin | None = None
    store: Store | None = None
    limits: Limits | None = None
    resume: bool = False
    attempts: int = 0
    reserved: int = 0
    settled: int = 0
    gaps: set[str] = field(default_factory=set)
    exceeded: set[str] = field(default_factory=set)

    def gap(self, code: str) -> None:
        if code not in self.gaps:
            logger.warning('[ORIGIN_BUDGET] observation incomplète : %s', code)
        self.gaps.add(code)


_CURRENT: ContextVar[Observation | None] = ContextVar('origin_observation', default=None)


def begin(mode: str, *, observation_id: str | None = None, trusted_replay: bool = False) -> None:
    if mode != 'log':
        _CURRENT.set(None)
        return
    obs = Observation(trusted_replay=trusted_replay)
    if observation_id is not None:
        obs.run_id = _identifier(observation_id)
    elif trusted_replay:
        raise OriginError('identité hôte obligatoire')
    _CURRENT.set(obs)


def end() -> None:
    _CURRENT.set(None)


def configure(config: Config, reader: Reader, rows: list[dict], *, resume: bool) -> None:
    obs = _CURRENT.get()
    if obs is None:
        return
    if len(rows) != 1 or type(rows[0].get('row_number')) is not int:
        obs.gap('attribution_ambiguë')
        return
    if not config.allowed_authors or not config.issue_provenance_check:
        obs.gap('provenance_non_configurée')
        return
    try:
        directory = Path(config.origin_budget_dir)
        if not directory.is_absolute() or directory.resolve() != directory or not directory.is_dir():
            raise OriginError('répertoire invalide')
        if directory.stat().st_mode & 0o077 or directory.stat().st_uid != os.geteuid():
            raise OriginError('répertoire non privé')
        for workspace in (config.data_dir.resolve(), config.state_root.resolve()):
            if directory == workspace or directory in workspace.parents or workspace in directory.parents:
                raise OriginError('registre non isolé des états de travail')
        parts = config.origin_budget_limits.split(',')
        if len(parts) != 4 or not all(p.isascii() and p.isdecimal() for p in parts):
            raise OriginError('plafonds explicites requis')
        obs.limits = Limits(int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3]))
        obs.origin = resolve_origin(reader, config.gitlab_base_url, config.tasks_project,
                                    rows[0]['row_number'], tuple(config.allowed_authors))
        store = Store(directory)
        store.usage(obs.origin.root)  # no bootstrap on missing/unattested roots
        obs.store = store
        obs.resume = resume
    except Exception:  # observation must not change execution, nor log remote text
        obs.gap('identité_ou_registre_non_vérifié')


def tagged(kind: str, call: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    if _CURRENT.get() is None:
        return call(*args, **kwargs)
    token = _KIND.set(kind)
    try:
        return call(*args, **kwargs)
    finally:
        _KIND.reset(token)


class DuplicateAttempt(OriginError):
    """A replay of a trusted host authorization is not a new attempt."""


def reserve_attempt(attempt: int, timeout: float) -> str | None:
    obs = _CURRENT.get()
    if obs is None:
        return None
    obs.attempts += 1
    if obs.store is None or obs.origin is None or obs.limits is None:
        obs.gap('tentative_non_attribuée')
        if obs.trusted_replay:
            raise OriginError('attribution hôte non confirmée')
        return None
    kind = 'technical' if attempt > 1 or (obs.resume and obs.attempts == 1) else _KIND.get()
    event = f'{obs.run_id}:{obs.attempts}'
    try:
        decision = obs.store.reserve(obs.origin, event, kind, max(1, math.ceil(timeout * 1000)),
                                     obs.limits, mode='log')
        if not decision.allowed:
            obs.gap('réservation_dupliquée')
            if obs.trusted_replay:
                raise DuplicateAttempt('tentative hôte déjà réservée')
            return None
        obs.reserved += 1
        obs.exceeded.update(decision.exceeded)
        if decision.exceeded:
            logger.warning('[ORIGIN_BUDGET] plafond projeté dépassé : %s', ', '.join(decision.exceeded))
        return event
    except DuplicateAttempt:
        raise
    except Exception:
        obs.gap('réservation_non_confirmée')
        if obs.trusted_replay:
            raise OriginError('réservation hôte non confirmée') from None
        return None


def settle_attempt(event: str | None, duration: float) -> None:
    obs = _CURRENT.get()
    if event is None or obs is None or obs.store is None or obs.origin is None:
        return
    try:
        obs.store.settle(obs.origin.root, event, math.ceil(duration * 1000))
        obs.settled += 1
    except Exception:
        obs.gap('règlement_non_confirmé')


def summary() -> dict | None:
    obs = _CURRENT.get()
    if obs is None:
        return None
    return {'mode': 'log', 'observation_id': obs.run_id,
            'root': obs.origin.root.encoded() if obs.origin is not None else None,
            'chain': list(obs.origin.chain) if obs.origin is not None else None,
            'attempts': obs.attempts, 'reserved': obs.reserved, 'settled': obs.settled,
            'exceeded_projected': sorted(obs.exceeded), 'gaps': sorted(obs.gaps),
            'complete': (obs.store is not None and not obs.gaps
                         and obs.attempts == obs.reserved == obs.settled)}
