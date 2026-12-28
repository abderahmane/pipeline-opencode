"""Client du service `agent` (lot 16, README « Conteneur IA séparé »).

Quand AGENT_RUNNER_URL est posé, opencode et les tests du repo (npm, mvn) ne tournent plus dans
le conteneur du pipeline, qui détient GITLAB_TOKEN, mais dans le service `agent`
(agent_server.py, docker-compose.agent.yml), qui n'a aucun secret du pipeline. Même si l'agent
lit /proc, l'environnement ou le disque, il n'y trouve pas le token.

Seules les variables propres à la commande (OPENCODE_CONFIG_CONTENT, réglages ECC...) sont
transmises ; le service part de son propre environnement. Les deux conteneurs montent les repos
au même chemin (/data).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from opencode_pipeline.operational_limits import setting

from .hardening import SECRET_ENV_VARS

logger = logging.getLogger(__name__)

URL_ENV = "AGENT_RUNNER_URL"
TOKEN_ENV = "AGENT_RUNNER_TOKEN"
HTTP_MARGIN_SEC = setting('agent_runner.http_margin_sec', 60)
DEFAULT_TIMEOUT_SEC = setting('agent_runner.default_timeout_sec', 3600)
# JSON escaping may multiply the two 4MiB output tails by six.
MAX_RESPONSE_BYTES = setting('agent_runner.max_response_bytes', 64 * 1024 * 1024)


def _bounded_response(response: Any) -> bytes:
    chunks: list[bytes] = []
    size = 0
    while True:
        part = response.read(min(65536, MAX_RESPONSE_BYTES + 1 - size))
        if not part:
            return b"".join(chunks)
        size += len(part)
        if size > MAX_RESPONSE_BYTES:
            raise OSError("service agent : réponse au-delà de 64 MiB")
        chunks.append(part)

# Jamais transmises au service agent : secrets, config git, chargeurs de code.
_DENIED_ENV = re.compile(
    r"^(GIT_|LD_|DYLD_|PIPELINE_GIT_|AGENT_RUNNER_|SCANNER_RUNNER_)|^(PATH|HOME|NODE_OPTIONS|BASH_ENV|ENV|PYTHONPATH)$"
)
# Lot 73 : variables de proxy transmises au service agent — leurs identifiants sont
# retirés (le service utilise le proxy interne du compose, sans authentification ; les
# credentials d'un proxy d'entreprise du pipeline n'ont rien à faire chez l'agent).
_PROXY_ENV_VARS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                             "http_proxy", "https_proxy", "all_proxy"})
# urllib suit HTTP(S)_PROXY : le service agent est sur le réseau interne, jamais derrière le proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _strip_proxy_userinfo(url: str) -> str:
    """Retire identifiant:mot-de-passe d'une URL de proxy (lot 73). Sans userinfo, l'URL
    est rendue inchangée."""
    parts = urlsplit(url if "://" in url else "http://" + url)
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def agent_url(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    return env.get(URL_ENV, "").strip().rstrip("/")


def is_denied_env(name: str) -> bool:
    return name in SECRET_ENV_VARS or bool(_DENIED_ENV.match(name))


def env_overrides(
    child_env: Mapping[str, str], base: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Variables de child_env absentes de `base` ou différentes : (transmises, refusées).

    Lot 73 : les URL de proxy transmises sont privées de leurs identifiants
    (`_strip_proxy_userinfo`) — le service agent parle au proxy interne du compose,
    jamais à un proxy d'entreprise authentifié du pipeline."""
    base = os.environ if base is None else base
    kept: dict[str, str] = {}
    dropped: list[str] = []
    for key, value in child_env.items():
        # Lot 27 : ces réglages de commande doivent remplacer l'environnement
        # du service agent, même s'ils sont identiques à celui du pipeline.
        command_controls = {"CI", "TASK_E2E_BASE_URL", "PLAYWRIGHT_JSON_OUTPUT_FILE",
                            "PLAYWRIGHT_JSON_OUTPUT_NAME", "PLAYWRIGHT_JSON_OUTPUT_DIR"}
        if base.get(key) == value and key not in command_controls:
            continue
        if is_denied_env(key):
            dropped.append(key)
        else:
            kept[key] = _strip_proxy_userinfo(value) if key in _PROXY_ENV_VARS else value
    return kept, sorted(dropped)


def _request(path: str, payload: dict[str, Any] | None, environ: Mapping[str, str] | None,
             timeout: float) -> dict[str, Any]:
    env = os.environ if environ is None else environ
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        agent_url(env) + path, data=data, method="GET" if data is None else "POST",
        headers={"Authorization": f"Bearer {env.get(TOKEN_ENV, '')}", "Content-Type": "application/json"},
    )
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            out = json.loads(_bounded_response(resp).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(1200).decode("utf-8", "replace")[:300]
        raise OSError(f"service agent : HTTP {exc.code} {detail}") from exc
    if not isinstance(out, dict):
        raise ValueError("service agent : réponse inattendue")
    return out


def health(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    return _request("/health", None, environ, 10)


def run_remote(
    cmd: Sequence[str], *, cwd: Path | str, timeout: float | None = None,
    env: Mapping[str, str] | None = None, stdout: Any = None, stderr: Any = None,
    capture_output: bool = False, text: bool = False, environ: Mapping[str, str] | None = None,
    **_ignored: Any,
) -> subprocess.CompletedProcess[Any]:
    """Même contrat que procgroup.run_in_process_group pour les usages du pipeline :
    TimeoutExpired au timeout, FileNotFoundError si la commande n'existe pas dans le service,
    stdout=<fichier> rempli avec la sortie (stderr=STDOUT : sortie fusionnée par le service)."""
    overrides, dropped = env_overrides(env or {})
    if dropped:
        logger.warning("[agent] variables non transmises au service agent : %s", ", ".join(dropped))
    payload = {"cmd": list(cmd), "cwd": str(cwd), "timeout": timeout, "env": overrides,
               "merge_stderr": stderr is subprocess.STDOUT}
    res = _request("/run", payload, environ, (timeout or DEFAULT_TIMEOUT_SEC) + HTTP_MARGIN_SEC)
    if res.get("not_found"):
        raise FileNotFoundError(str(res.get("stderr") or cmd[0]))
    out, err = str(res.get("stdout") or ""), str(res.get("stderr") or "")
    if stdout is not None and hasattr(stdout, "write"):
        stdout.write(out)
        if err:
            # Lot 94 : en mode fusion (stderr=STDOUT), le stderr de l'enfant est
            # DÉJÀ dans `stdout` du service — son champ `stderr` ne porte alors
            # qu'une erreur de LANCEMENT (commande jamais lancée : cgroup délégué
            # absent, lot 84 → returncode 126) ou de capture. L'ancienne condition
            # (« stderr is not subprocess.STDOUT ») le jetait exactement là où
            # l'opérateur le cherche : échec 126 muet, log vide, extrait console
            # vide (repro lot 94). Il est désormais écrit dans le log de la tâche,
            # préfixé pour le distinguer de la sortie d'une commande qui aurait
            # tourné. Hors fusion, `stderr` est le stderr de l'enfant : écrit tel
            # quel (comportement inchangé), sans préfixe.
            if stderr is subprocess.STDOUT:
                stdout.write("[AGENT] " + err + ("" if err.endswith("\n") else "\n"))
            else:
                stdout.write(err if err.endswith("\n") else err + "\n")
        out, err = "", ""
    if res.get("timed_out"):
        raise subprocess.TimeoutExpired(list(cmd), timeout or 0, output=out, stderr=err)
    o: Any = out if text else out.encode("utf-8")
    e: Any = err if text else err.encode("utf-8")
    result: subprocess.CompletedProcess[Any] = subprocess.CompletedProcess(list(cmd), int(res.get("returncode", 1)),
                                       o if capture_output else None, e if capture_output else None)
    # Le caller OpenCode ne doit pas prendre un rapport ECC tronqué pour un succès.
    result.output_truncated = bool(res.get("stdout_truncated") or res.get("stderr_truncated"))  # type: ignore[attr-defined]
    return result
