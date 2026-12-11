"""Versioned PA/n8n V14 capabilities, not a replacement for runtime REPOS."""
from __future__ import annotations

import json
import re
from pathlib import Path

MANIFEST = Path(__file__).with_name("pa_n8n_repositories.json")
_CAPS = {"pa", "pipeline", "correction", "chain", "dispatch"}


def supported_repositories(path: Path = MANIFEST) -> frozenset[str]:
    raw = path.read_bytes()
    if len(raw) > 32_768:
        raise ValueError("contrat dépôts trop grand")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema") != "pa-n8n-repositories/v1":
        raise ValueError("schéma du contrat dépôts invalide")
    rows = data.get("repositories")
    if not isinstance(rows, list) or not rows:
        raise ValueError("liste de dépôts invalide")
    seen: set[str] = set()
    supported: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != _CAPS | {"name"}:
            raise ValueError("capacités de dépôt invalides")
        name = row["name"]
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name)
                or name in seen or any(type(row[cap]) is not bool for cap in _CAPS)):
            raise ValueError("dépôt ou capacité invalide")
        seen.add(name)
        if all(row[cap] for cap in ("pa", "pipeline", "correction", "chain")):
            supported.add(name)
    if not supported:
        raise ValueError("aucun dépôt PA/n8n pris en charge")
    return frozenset(supported)
