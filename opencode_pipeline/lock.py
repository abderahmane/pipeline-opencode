"""
Verrou anti-exécution concurrente, tenu par le noyau pendant tout le run.

fcntl.flock() sur un descripteur gardé ouvert : tant que le processus vit, le verrou
est tenu, quelle que soit la durée du run ; s'il meurt (crash, SIGKILL, OOM), le noyau
le libère aussitôt. Plus d'âge à deviner, plus de vol du verrou d'un run long, et
release_lock() ne retire que le verrou détenu par CE processus.

Limite : DATA_DIR doit être un système de fichiers local (volume Docker ou disque de
l'hôte). flock n'est pas un verrou distribué : pas de runs sur plusieurs machines via NFS.

Migration : un fichier au format de l'ancienne version (horodatage seul, sans flock)
peut appartenir à un run de l'ancienne version encore actif. Il est respecté tant
qu'il est plus jeune que stale_minutes (LOCK_STALE_MINUTES).
"""
from __future__ import annotations

import datetime as dt
import fcntl
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_STALE_MINUTES = 120
_MAX_ATTEMPTS = 3
_MARKER = "opencode-pipeline-lock/v2"
_held: dict[str, int] = {}  # chemin absolu -> descripteur verrouillé par ce processus


def _timestamp() -> str:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None).isoformat() + "Z"


def _age_minutes(path: Path) -> float:
    return (time.time() - path.stat().st_mtime) / 60


def _read(fd: int) -> str:
    os.lseek(fd, 0, os.SEEK_SET)
    return os.read(fd, 4096).decode("utf-8", "replace").strip()


def _same_file(fd: int, path: Path) -> bool:
    """Le chemin désigne-t-il encore le fichier ouvert (pas retiré/remplacé entre-temps) ?"""
    try:
        on_disk = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (held.st_dev, held.st_ino) == (on_disk.st_dev, on_disk.st_ino)


def acquire_lock(lock_file: Path, stale_minutes: int = DEFAULT_STALE_MINUTES) -> tuple[bool, str]:
    """Tente d'acquérir le verrou sans attendre. Retourne (succès, message)."""
    key = os.path.abspath(lock_file)
    if key in _held:
        return False, "un pipeline est déjà en cours (verrou détenu par ce processus)"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(_MAX_ATTEMPTS):
        try:
            fd = os.open(lock_file, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        except OSError as exc:  # lien symbolique (ELOOP), permissions... : on refuse
            return False, f"verrou inaccessible ({exc.strerror})"
        keep = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                holder = _read(fd).removeprefix(_MARKER).strip() or "?"
                return False, f"un pipeline est déjà en cours (verrou posé le {holder})"
            if not _same_file(fd, lock_file):
                continue  # retiré/remplacé entre open et flock : on retente sur le nouveau
            content = _read(fd)
            # Fichier vide : créé à l'instant par ce open (ou ancien run mort avant d'écrire).
            if content and not content.startswith(_MARKER):
                age = _age_minutes(lock_file)
                if age < stale_minutes:
                    return False, f"un pipeline est déjà en cours (verrou ancien format posé le {content or '?'})"
                if content:
                    logger.warning("Verrou ancien format périmé (%.0f min) — remplacement.", age)
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{_MARKER} {_timestamp()} pid={os.getpid()}\n".encode())
            _held[key] = fd
            keep = True
            return True, "verrou acquis"
        finally:
            if not keep:
                os.close(fd)
    return False, "verrou disputé par un autre run, abandon"


def release_lock(lock_file: Path) -> None:
    """Libère le verrou de CE processus ; ne touche jamais au verrou d'un autre run."""
    fd = _held.pop(os.path.abspath(lock_file), None)
    if fd is None:
        logger.warning("release_lock : verrou non détenu par ce processus — laissé en place.")
        return
    try:
        if _same_file(fd, lock_file):
            lock_file.unlink(missing_ok=True)  # retiré AVANT de lâcher le flock
    finally:
        os.close(fd)
