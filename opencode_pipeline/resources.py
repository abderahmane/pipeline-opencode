"""Mémoire : détection des tests tués faute de mémoire (OOM) et pic mémoire du conteneur.

Pourquoi : sous `docker run --memory=... --memory-swap=...` (sans swap), un dépassement fait
tuer un processus par le noyau (SIGKILL, code 137). Vu du pipeline, ça ressemble à un échec de
tests ordinaire, et l'auto-correction demanderait alors à l'IA de « corriger » du code sain.
`memory_failure_reason` reconnaît ces cas pour que le pipeline s'arrête net, sans auto-correction.

Le pic mémoire vient du cgroup du conteneur (`memory.peak`, cgroup v2, noyau >= 5.19 ; repli
cgroup v1). Avec `docker run --rm` par run, c'est le pic du run. Hors conteneur, c'est celui du
cgroup courant : indicatif seulement.
"""
from __future__ import annotations

import re
from pathlib import Path

from .git_ops import CmdResult

CGROUP_ROOT = Path("/sys/fs/cgroup")

# Au-delà de ce pourcentage de la limite --memory, le récap Telegram ajoute un avertissement.
NEAR_LIMIT_PCT = 90.0

# Code renvoyé par git_ops.run quand c'est NOTRE timeout qui a tué le groupe : pas un OOM.
_TIMEOUT_EXIT_CODE = 124

_OOM_EXIT_CODES = {
    137: "processus tué par SIGKILL (code 137), très probablement faute de mémoire",
    -9: "processus tué par SIGKILL, très probablement faute de mémoire",
}

_OOM_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"JavaScript heap out of memory|Reached heap limit"), "tas Node saturé (JavaScript heap out of memory)"),
    (re.compile(r"java\.lang\.OutOfMemoryError"), "mémoire JVM saturée (java.lang.OutOfMemoryError)"),
    (re.compile(r"The forked VM terminated without (?:properly )?saying goodbye"),
     "JVM de test Surefire disparue (souvent faute de mémoire)"),
    (re.compile(r"npm (?:ERR!|error) signal SIGKILL"), "commande npm tuée par SIGKILL"),
    (re.compile(r"Chrome ?Headless[^\n]{0,80}?\bcrashed", re.IGNORECASE),
     "Chromium a planté (souvent faute de mémoire ou de /dev/shm)"),
)

# Seule la fin de la sortie est examinée : c'est là que ces messages apparaissent.
_TAIL_CHARS = 20000

# cgroup v1 : « pas de limite » s'écrit comme un entier énorme (ex. 9223372036854771712).
_UNLIMITED = 1 << 60


def memory_failure_reason(result: CmdResult) -> str | None:
    """Cause lisible si `result` est un échec dû à la mémoire, sinon None.

    Jamais pour un succès, ni pour un timeout du pipeline (code 124) : ce dernier tue lui-même
    le groupe de processus par SIGKILL, ce qui n'a rien à voir avec la mémoire."""
    if result.ok or result.exit_code == _TIMEOUT_EXIT_CODE:
        return None
    if result.exit_code in _OOM_EXIT_CODES:
        return _OOM_EXIT_CODES[result.exit_code]
    tail = ((result.stdout or "")[-_TAIL_CHARS:]) + "\n" + ((result.stderr or "")[-_TAIL_CHARS:])
    for pattern, reason in _OOM_PATTERNS:
        if pattern.search(tail):
            return reason
    return None


def _read_int(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        value = int(raw)
    except ValueError:  # « max » (pas de limite, cgroup v2) ou contenu illisible
        return None
    return value if value > 0 else None


def read_memory_peak(cgroup_root: Path = CGROUP_ROOT) -> int | None:
    """Pic mémoire du cgroup en octets, ou None si indisponible (hors Linux, noyau trop ancien...)."""
    for rel in ("memory.peak", "memory/memory.max_usage_in_bytes"):
        value = _read_int(cgroup_root / rel)
        if value is not None:
            return value
    return None


def read_memory_limit(cgroup_root: Path = CGROUP_ROOT) -> int | None:
    """Limite mémoire du cgroup (--memory) en octets, ou None s'il n'y en a pas."""
    for rel in ("memory.max", "memory/memory.limit_in_bytes"):
        value = _read_int(cgroup_root / rel)
        if value is not None:
            return value if value < _UNLIMITED else None
    return None


def format_bytes(n: int) -> str:
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} Go"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.0f} Mo"
    return f"{n / 1024:.0f} Ko"


def memory_summary_line(cgroup_root: Path = CGROUP_ROOT) -> str | None:
    """Ligne du récap Telegram, ou None si le pic est indisponible."""
    peak = read_memory_peak(cgroup_root)
    if peak is None:
        return None
    limit = read_memory_limit(cgroup_root)
    if limit is None:
        return f"🧠 Pic mémoire : {format_bytes(peak)} (pas de limite --memory)"
    pct = peak * 100 / limit
    line = f"🧠 Pic mémoire : {format_bytes(peak)} / {format_bytes(limit)} ({pct:.0f} %)"
    if pct >= NEAR_LIMIT_PCT:
        line += " ⚠️ proche de la limite"
    return line
