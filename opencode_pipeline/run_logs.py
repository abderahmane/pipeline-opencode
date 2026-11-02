"""Logs plats et uniques, associés au run courant sans modifier la Config partagée."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from collections.abc import Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

DEFAULT_LOG_BASE_URL = "http://localhost:7000/"
LOG_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}\.log$")


def normalize_log_base_url(raw: str) -> str:
    """HTTP(S) avec préfixe de reverse proxy ; aucun secret ni query/fragment."""
    message = "LOG_BASE_URL : URL HTTP(S) sans identifiants, query ni fragment attendue"
    try:
        if not raw or re.search(r"[\s\\<>\"'`]", raw):
            raise ValueError(message)
        parts = urlsplit(raw)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.query or parts.fragment):
            raise ValueError(message)
        port = parts.port
        if port is not None and not 1 <= port <= 65535:
            raise ValueError(message)
        if any(p in (".", "..") for p in parts.path.split("/")) or "%" in parts.path:
            raise ValueError(message)
        return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/", "", ""))
    except ValueError:
        raise ValueError(message) from None


def viewer_url(base: str, *, name: str | None = None, run_id: str | None = None) -> str:
    base = normalize_log_base_url(base)
    params = {}
    if name is not None:
        if not LOG_NAME.fullmatch(name):
            raise ValueError("Nom de log invalide")
        params["log"] = name
    if run_id is not None:
        if not re.fullmatch(r"[a-f0-9]{32}", run_id):
            raise ValueError("Identifiant de run invalide")
        params["run"] = run_id
    return base + ("?" + urlencode(params) if params else "")


def log_locations(path: Path, *, base_url: str | None = None,
                  environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Où lire un fichier de log : chemin complet dans le conteneur, chemin sur l'HÔTE et lien file://
    (si HOST_DATA_DIR donne le dossier de l'hôte monté sur DATA_DIR), lien de la visionneuse web.

    Le pipeline voit ses logs sous /data/.pipeline-logs ; sur le serveur ils sont dans le dossier des
    repos (REPOS_DIR, ./data par défaut). Sans HOST_DATA_DIR on ne peut que citer le chemin du conteneur."""
    env = os.environ if environ is None else environ
    path = Path(path)
    found: dict[str, str] = {"conteneur": str(path)}
    raw_host = env.get("HOST_DATA_DIR", "").strip()
    host_root = Path(raw_host).expanduser() if raw_host else None
    if host_root is not None and host_root.is_absolute():
        try:
            relative = path.relative_to(env.get("DATA_DIR", "/data").rstrip("/") or "/data")
        except ValueError:
            relative = None
        if relative is not None:
            host = host_root / relative
            found["hôte"] = str(host)
            found["fichier"] = host.as_uri()
    try:
        found["visionneuse"] = viewer_url(base_url or env.get("LOG_BASE_URL") or DEFAULT_LOG_BASE_URL, name=path.name)
    except ValueError:
        pass
    return found


def describe_log(path: Path, *, base_url: str | None = None,
                 environ: Mapping[str, str] | None = None) -> str:
    """Une ligne lisible : « conteneur=… | hôte=… | fichier=file://… | visionneuse=http://… »."""
    return " | ".join(f"{k}={v}" for k, v in log_locations(path, base_url=base_url, environ=environ).items())


@dataclass
class RunLogs:
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    entries: list[dict] = field(default_factory=list)


_CURRENT: ContextVar[RunLogs | None] = ContextVar("pipeline_run_logs", default=None)


def begin_run() -> Token:
    return _CURRENT.set(RunLogs())


def end_run(token: Token) -> None:
    _CURRENT.reset(token)


def current_run() -> RunLogs | None:
    return _CURRENT.get()


def _component(raw: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", raw).strip(".")[:60] or "log"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return safe + "-" + digest


def register_log(path: Path, *, repo: str | None = None, issue: int | None = None,
                 phase: str = "task") -> None:
    if not LOG_NAME.fullmatch(path.name):
        raise ValueError("Nom de log invalide")
    state = current_run()
    if state is not None and not any(e["name"] == path.name for e in state.entries):
        state.entries.append({"name": path.name, "repo": repo, "issue": issue, "phase": phase})


def allocate_log(log_dir: Path, stem: str, *, repo: str | None = None,
                 issue: int | None = None, phase: str = "task") -> Path:
    """Réserve un nouveau fichier 0600 O_EXCL ; même nom historique jamais écrasé.
    Un fichier vide signifie appel planifié/interrompu avant la première sortie.
    Les retries d'un appel gardent ce fichier, mais tout nouvel appel en crée un.
    """
    state = current_run()
    run_id = state.run_id if state else uuid.uuid4().hex
    log_dir.mkdir(parents=True, exist_ok=True)
    for _ in range(10):
        name = f"run-{run_id}-{_component(stem)}-{uuid.uuid4().hex[:8]}.log"
        path = log_dir / name
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        register_log(path, repo=repo, issue=issue, phase=phase)
        logger.info("[logs] Fichier de log (%s) : %s", phase, describe_log(path))
        return path
    raise OSError("Impossible de réserver un log unique")


def log_manifest() -> list[dict]:
    state = current_run()
    return [dict(e) for e in state.entries] if state else []


def task_log_links(base: str, row: int) -> str:
    state = current_run()
    entries = [e for e in state.entries if e.get("issue") == row] if state else []
    if not entries:
        return "Aucun log IA produit pour cette tâche dans ce run."
    return "\n".join(f"Log {e.get('repo') or e['phase']} : {viewer_url(base, name=e['name'])}"
                     for e in entries)
