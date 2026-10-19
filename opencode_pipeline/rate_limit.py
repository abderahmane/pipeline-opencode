"""Limite de débit (IA ou API GitLab) : remise en file avec délai anti-boucle (lot 37).

Une tâche qui échoue sur une limite de débit (provider IA en 429/quota, API GitLab
saturée) n'est PAS un bug : la mettre en `status::error` oblige un humain à tout
relabelliser. À la place, la tâche est remise en `status::todo` et sera reprise par un
run ultérieur — le travail déjà fait reste sur la branche, reprenable avec
`--issue N --resume` (lot 32).

Deux garde-fous anti-boucle (sinon une panne de quota prolongée reprendrait la même
tâche à chaque cron, indéfiniment) :
- DÉLAI : une issue remise en file n'est reprise au plus tôt qu'après
  TASK_RATE_LIMIT_BACKOFF_SEC (défaut 600 s) — `backoff_active()` ;
- PLAFOND : au plus TASK_RATE_LIMIT_REQUEUE_MAX (défaut 3) remises en file par issue
  et par fenêtre glissante de WINDOW_SEC (6 h) — au-delà, `record_requeue()` retourne
  « exhausted » et la tâche repasse en `status::error` définitif (humain requis).

L'état vit dans STATE_DIR (`.pipeline-rate-limit.json`, écriture durcie 0600) : hors du
volume éventuellement monté par l'agent, jamais committé.
"""
from __future__ import annotations

import json
import logging
import time

from .config import Config
from .hardening import write_state_file

logger = logging.getLogger(__name__)

# Fenêtre glissante de comptage des remises en file par issue. Au-delà, le compteur
# repart de zéro : une panne de quota vieille de plusieurs heures n'empêche pas une
# nouvelle série de remises en file.
WINDOW_SEC = 6 * 3600


def _entry(state: dict, row: int) -> dict | None:
    value = state.get(str(row))
    return value if isinstance(value, dict) else None


def _count(entry: dict | None) -> int:
    if not entry:
        return 0
    try:
        return int(entry.get("count") or 0)
    except (TypeError, ValueError):
        return 0


def _last(entry: dict | None) -> float:
    if not entry:
        return 0.0
    try:
        return float(entry.get("last") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def load_state(config: Config) -> dict:
    """État anti-boucle lu depuis STATE_DIR ; {} si absent ou illisible (jamais bloquant)."""
    try:
        data = json.loads(config.rate_limit_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(config: Config, state: dict) -> None:
    try:
        config.rate_limit_file.parent.mkdir(parents=True, exist_ok=True)
        write_state_file(config.rate_limit_file, json.dumps(state, sort_keys=True))
    except OSError as exc:
        logger.warning("[DÉBIT] état anti-boucle non écrit : %s", exc)


def record_requeue(config: Config, row: int, *, now: float | None = None) -> str:
    """Enregistre une remise en file pour l'issue `row`.

    Retourne « requeue » si la limite de remises n'est pas atteinte (la tâche peut
    repartir en status::todo), « exhausted » sinon (status::error définitif pour cette
    fenêtre). L'état est purgé des entrées sorties de la fenêtre."""
    now = time.time() if now is None else now
    state = load_state(config)
    entry = _entry(state, row)
    count = _count(entry)
    last = _last(entry)
    if now - last > WINDOW_SEC:
        count = 0
    count += 1
    state = {key: value for key, value in state.items()
             if isinstance(value, dict) and now - _last(value) <= WINDOW_SEC}
    state[str(row)] = {"count": count, "last": now}
    _save_state(config, state)
    return "requeue" if count <= config.rate_limit_requeue_max else "exhausted"


def backoff_active(config: Config, row: int, *, now: float | None = None) -> bool:
    """Vrai tant que le délai anti-boucle d'une remise en file récente court.

    L'issue reste status::todo mais n'est pas reprise par le run courant."""
    now = time.time() if now is None else now
    last = _last(_entry(load_state(config), row))
    if last <= 0:
        return False
    return now - last < config.rate_limit_backoff_sec
