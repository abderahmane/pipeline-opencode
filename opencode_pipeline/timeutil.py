"""Lecture tolérante des horodatages ISO 8601 écrits par le pipeline.

Une seule fonction, partagée par main.py (--stats) et watchdog.py. Les fichiers
concernés (historique, heartbeat, état d'alerte) ont été écrits par plusieurs
versions, avec ou sans fuseau, parfois avec un « Z » final, et peuvent être
corrompus. Comparer une date sans fuseau à une date avec fuseau lève TypeError :
tout est donc ramené en UTC avec fuseau.

Aucune dépendance interne, pour que le watchdog reste utilisable si le reste est cassé.
"""
from __future__ import annotations

import datetime as dt


def parse_utc(value: object) -> dt.datetime | None:
    """ISO 8601 → datetime UTC avec fuseau. Sans fuseau = UTC. Absent ou illisible → None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)
