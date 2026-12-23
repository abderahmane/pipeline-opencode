"""Service `agent` (lot 16, README « Conteneur IA séparé »).

Lancé dans un conteneur SANS les secrets du pipeline (docker-compose.agent.yml) :
  python3 -m opencode_pipeline.agent_server
Exécute, pour le pipeline, opencode et les tests du repo :
- commandes autorisées : ALLOWED_COMMANDS seulement (pas de shell, pas de git) ;
- dossier de travail obligatoirement sous AGENT_WORKSPACE_ROOT (/data) ;
- variables transmises filtrées (agent_runner.is_denied_env) ;
- jeton AGENT_RUNNER_TOKEN obligatoire (32 caractères minimum) ;
- refuse de démarrer si un secret du pipeline (GITLAB_TOKEN...) est présent.
"""
from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import selectors
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

from . import cgroups, devmode
from .agent_runner import TOKEN_ENV, is_denied_env
from .hardening import INTERNAL_SECRET_ENV_VARS, SECRET_ENV_VARS, deny_proc_inspection
from .output_redaction import SecretStream, redact_known
from .procgroup import enable_subreaper, run_in_process_group

logger = logging.getLogger(__name__)

_AGENT_COMMANDS = frozenset({"opencode", "npm", "npx", "mvn", "gradle", "node", "flutter", "dart", "python3",
                             "php", "dotnet", "go", "cargo", "bundle"})
SCANNER_COMMANDS = frozenset({"semgrep", "trivy"})
# Le code de depot (npm, node, mvn, etc.) ne recoit pas les secrets des IA.
# IMPORTANT : le montage OAuth partage dans le conteneur reste un risque distinct.
_MODEL_PROVIDER_PREFIXES = (
    "OPENAI_", "ANTHROPIC_", "GOOGLE_", "GEMINI_", "GROQ_", "MISTRAL_",
    "DEEPSEEK_", "OPENROUTER_", "XAI_", "AZURE_", "COHERE_", "PERPLEXITY_",
    "TOGETHER_", "FIREWORKS_", "HF_", "HUGGINGFACE_", "OLLAMA_", "VLLM_",
    "OPENCODE_", "OMNIROUTE_",
)
_SENSITIVE_ENV_NAME = re.compile(
    r"(?:API_KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|PRIVATE_KEY|ACCESS_KEY|AUTH)", re.I
)


def _model_secret_or_config(name: str) -> bool:
    return name.startswith(_MODEL_PROVIDER_PREFIXES) or bool(_SENSITIVE_ENV_NAME.search(name))


def allowed_commands(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Commandes du service. Service `scanner` : AGENT_ROLE=scanner → semgrep et trivy SEULEMENT (aucun outil de
    build, aucun opencode) ; toute autre valeur de AGENT_ROLE est refusée au démarrage (main)."""
    env = os.environ if environ is None else environ
    return SCANNER_COMMANDS if env.get("AGENT_ROLE", "").strip() == "scanner" else _AGENT_COMMANDS


ALLOWED_COMMANDS = allowed_commands()
MAX_OUTPUT = 4 * 1024 * 1024
MAX_BODY = 1024 * 1024
MIN_TOKEN_LEN = 32
# Une seule commande globale : le subreaper nettoie à l'échelle du processus.
_EXECUTION = threading.Lock()
_ACTIVE: dict[str, Any] = {}   # flux de sortie de la commande en cours (lus par le battement)
DEFAULT_CONNECTIONS = setting('agent_server.default_connections', 8)
DEFAULT_READ_TIMEOUT = setting('agent_server.default_read_timeout', 5.0)
DEFAULT_REQUEST_DEADLINE = setting('agent_server.default_request_deadline', 15.0)
DEFAULT_WRITE_TIMEOUT = setting('agent_server.default_write_timeout', 10.0)
MAX_TIMEOUT_SEC = setting('agent_server.max_timeout_sec', 86400)  # 24 h, y compris si timeout est omis/null


def cgroup_health(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """État du confinement cgroup vu par le service (lot 94, contrat /health v3).

    Le refus fermé du lot 84 (CgroupRequiredError → returncode 126) rendait sa
    cause dans les logs du SERVICE seul : l'opérateur voyait un échec muet côté
    pipeline (extrait vide — repro lot 94). Le contrat expose désormais
    {ready, required, detail} : le précontrôle de démarrage (startup_check) et
    make check-agent (config_check) détectent une délégation manquante AVANT un
    run, avec le geste à faire (CGROUP_DELEGUE, chown, PIPELINE_CGROUP_REQUIRED)."""
    pret, detail = cgroups.readiness(dict(environ) if environ is not None else None)
    return {"ready": pret, "required": cgroups.required(dict(environ) if environ is not None else None),
            "detail": detail}


class AgentBusy(RuntimeError):
    pass


def server_limits(environ: Mapping[str, str]) -> tuple[int, float, float, float]:
    def number(name: str, default: float, low: float, high: float) -> float:
        try:
            result = float(environ.get(name, str(default)))
        except ValueError:
            raise ValueError(f"{name} invalide") from None
        if not math.isfinite(result) or not low <= result <= high:
            raise ValueError(f"{name} hors limites ({low}..{high})")
        return result
    connections = number("AGENT_MAX_CONNECTIONS", DEFAULT_CONNECTIONS, 2, 64)
    if not connections.is_integer():
        raise ValueError("AGENT_MAX_CONNECTIONS doit être entier")
    return (int(connections),
            number("AGENT_READ_TIMEOUT_SEC", DEFAULT_READ_TIMEOUT, 0.1, 120),
            number("AGENT_REQUEST_DEADLINE_SEC", DEFAULT_REQUEST_DEADLINE, 0.1, 300),
            number("AGENT_WRITE_TIMEOUT_SEC", DEFAULT_WRITE_TIMEOUT, 0.1, 120))


class LimitedHTTPServer(ThreadingHTTPServer):
    """Pas de file de commandes : concurrence HTTP bornée, refus immédiat."""
    daemon_threads = True
    block_on_close = False

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler],
                 limits: tuple[int, float, float, float]) -> None:
        self.max_connections, self.read_timeout, self.request_deadline, self.write_timeout = limits
        self.slots = threading.BoundedSemaphore(self.max_connections)
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(min(self.write_timeout, 0.1))
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nRetry-After: 1\r\n"
                                b"Connection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class BadRequest(ValueError):
    pass


def workspace_root(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get("AGENT_WORKSPACE_ROOT", "/data")).resolve()


def present_secrets(environ: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if environ is None else environ
    return sorted(n for n in (*SECRET_ENV_VARS, "PIPELINE_GIT_TOKEN", "SCANNER_RUNNER_TOKEN") if env.get(n))


def validate_request(payload: Any, root: Path) -> tuple[list[str], Path, float, dict[str, str], bool]:
    if not isinstance(payload, dict):
        raise BadRequest("requête JSON attendue")
    cmd = payload.get("cmd")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) for c in cmd):
        raise BadRequest("cmd : liste de chaînes attendue")
    if cmd[0] not in ALLOWED_COMMANDS:
        raise BadRequest(f"commande refusée : {cmd[0]!r}")
    cwd = Path(str(payload.get("cwd") or "")).resolve()
    if cwd != root and root not in cwd.parents:
        raise BadRequest(f"cwd hors de {root}")
    timeout = payload.get("timeout")
    if timeout is None:
        timeout = MAX_TIMEOUT_SEC
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or timeout <= 0 or timeout > MAX_TIMEOUT_SEC or not math.isfinite(timeout)):
        raise BadRequest(f"timeout invalide (0 < timeout <= {MAX_TIMEOUT_SEC})")
    env = payload.get("env") or {}
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise BadRequest("env : objet de chaînes attendu")
    denied = sorted(k for k in env if is_denied_env(k))
    if denied:
        raise BadRequest(f"variables refusées : {', '.join(denied)}")
    return cmd, cwd, float(timeout), env, bool(payload.get("merge_stderr"))


class _OutputTail:
    """Draine un pipe sans buffer illimité ni fichier temporaire non borné.
    Mémoire : MAX_OUTPUT octets + un bloc de lecture par flux.
    """
    def __init__(self, secret_env: Mapping[str, str] | None = None) -> None:
        self.redactor = SecretStream(os.environ, secret_env or {})
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        self.tail = bytearray()
        self.total = 0
        self.error: OSError | None = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._drain, daemon=True)
        try:
            self.thread.start()
        except BaseException:
            os.close(self.read_fd)
            os.close(self.write_fd)
            raise

    def _drain(self) -> None:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.read_fd, selectors.EVENT_READ)
                final_remaining = MAX_OUTPUT + 65536
                while True:
                    if not selector.select(0.1):
                        if self.stop.is_set():
                            break
                        continue
                    try:
                        chunk = os.read(self.read_fd, 65536)
                    except BlockingIOError:
                        if self.stop.is_set():
                            break
                        continue
                    if not chunk:
                        break
                    self.total += len(chunk)
                    self._append(self.redactor.feed(chunk))
                    # Un descendant échappé gardant son fd ouvert ne doit pas
                    # retenir la réponse indéfiniment après l'arrêt du groupe.
                    if self.stop.is_set():
                        final_remaining -= len(chunk)
                        if final_remaining <= 0:
                            break
        except OSError as exc:
            self.error = exc
        finally:
            self._append(self.redactor.finish())
            os.close(self.read_fd)

    def _append(self, data: bytes) -> None:
        self.tail.extend(data)
        if len(self.tail) > MAX_OUTPUT:
            del self.tail[:-MAX_OUTPUT]

    def finish(self) -> None:
        os.close(self.write_fd)
        self.stop.set()
        self.thread.join()

    def text(self) -> str:
        return bytes(self.tail).decode("utf-8", "replace")


# --- Surveillance des commandes longues (battement, chien de garde flutter, garde d'inactivité IA) -------------
HEARTBEAT_SEC = setting('agent_server.heartbeat_sec', 30)
DEFAULT_FLUTTER_TEST_MAX_SEC = setting('agent_server.default_flutter_test_max_sec', 600.0)
DEFAULT_AI_STALL_SEC = setting('agent_server.default_ai_stall_sec', 300.0)
DEFAULT_AI_QUIET_SEC = setting('agent_server.default_ai_quiet_sec', 120.0)
_SEEN: dict[int, float] = {}


def _env_float(name: str, default: float) -> float:
    """Réglage numérique de l'environnement du service ; valeur invalide ou négative : défaut."""
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def _process_table() -> dict[int, tuple[int, str, str, list[bytes]]]:
    """Processus du conteneur lus dans /proc : pid -> (parent, nom, état, arguments).
    Le chien de garde et le battement ne dépendent d'aucun outil (ps, docker top) : /proc seul."""
    table: dict[int, tuple[int, str, str, list[bytes]]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as fh:
                data = fh.read()
            rest = data[data.rindex(")") + 2:].split()
            name = data[data.index("(") + 1:data.rindex(")")]
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                args = fh.read().split(b"\0")
            table[int(entry)] = (int(rest[1]), name, rest[0], args)
        except (OSError, ValueError, IndexError):
            continue
    return table


def _tree(table: Mapping[int, tuple[int, str, str, list[bytes]]], roots: set[int]) -> set[int]:
    """Les racines données et tous leurs descendants."""
    found = set(roots)
    changed = True
    while changed:
        changed = False
        for pid, (ppid, _name, _state, _args) in table.items():
            if pid not in found and ppid in found:
                found.add(pid)
                changed = True
    return found


def _descendants() -> str:
    """Descendants du serveur sous la forme « nom:état » : diagnostic du battement (qui tourne, qui dort)."""
    table = _process_table()
    found = _tree(table, {os.getpid()}) - {os.getpid()}
    return ", ".join(sorted(f"{table[p][1]}:{table[p][2]}" for p in found if p in table)) or "aucun"


def _kill_pids(pids: set[int]) -> None:
    for victim in sorted(pids, reverse=True):   # enfants d'abord
        try:
            os.kill(victim, 9)
        except OSError:
            pass


def _kill_descendants() -> None:
    """Tue la commande en cours et tous ses descendants (jamais le serveur lui-même)."""
    _kill_pids(_tree(_process_table(), {os.getpid()}) - {os.getpid()})


def _kill_stuck_flutter_tests(max_age: float) -> None:
    """Filet : un `flutter test` (outil Dart + compilateur) vu depuis plus de max_age s est tué.
    Une suite normale dure environ une minute ; au-delà l'outil est figé et la commande appelante
    (IA ou pipeline) attendrait jusqu'à son timeout. L'âge est mesuré depuis la première observation
    du processus (les durées de ps ne sont pas fiables dans tous les conteneurs). max_age <= 0 : désactivé."""
    if max_age <= 0:
        return
    now = time.monotonic()
    table = _process_table()
    tests = {pid for pid, (_p, _n, _s, args) in table.items()
             if any(a.endswith(b"flutter_tools.snapshot") for a in args) and b"test" in args}
    for gone in [p for p in _SEEN if p not in tests]:
        del _SEEN[gone]
    for pid in sorted(tests):
        first = _SEEN.setdefault(pid, now)
        if now - first <= max_age:
            continue
        victims = _tree(table, {pid})
        logger.warning("[agent] flutter test figé depuis %d s : arrêt des processus %s",
                       int(now - first), sorted(victims))
        _kill_pids(victims)


def _repo_fingerprint(cwd: Path) -> str | None:
    """Empreinte de l'état du dépôt : sortie de `git status` (fichiers non suivis compris, fichiers ignorés
    exclus) + heure de modification du plus récent des fichiers listés. Elle change dès qu'un fichier est créé,
    modifié ou supprimé ; None si git est inutilisable (la garde ne conclut alors à aucune inactivité)."""
    try:
        proc = subprocess.run(
            ["git", "-c", f"safe.directory={cwd}", "--no-optional-locks", "status", "--porcelain",
             "--untracked-files=all"],
            cwd=cwd, capture_output=True, text=True, timeout=15,
            env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "/tmp"),
                 "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    newest = 0
    for line in proc.stdout.splitlines():
        name = line[3:].split(" -> ")[-1].strip('"')
        try:
            newest = max(newest, os.stat(cwd / name).st_mtime_ns)
        except OSError:
            pass
    return f"{proc.stdout}|{newest}"


def _is_ai_run(cmd: list[str]) -> bool:
    return len(cmd) >= 2 and Path(cmd[0]).name == "opencode" and cmd[1] == "run"


def _output_tail(stream: Any, size: int = 400) -> str:
    """Derniers caractères reçus (déjà masqués par SecretStream), sur une ligne : DEV_MODE seulement."""
    if stream is None:
        return ""
    shown = bytes(stream.tail[-size:]).decode("utf-8", "replace").replace("\n", " ⏎ ").strip()
    # Le masqueur de secrets retient les derniers octets le temps de vérifier qu'ils n'en contiennent pas un.
    held = len(getattr(getattr(stream, "redactor", None), "pending", b""))
    return shown + (f" (+{held} o retenus pour le masquage des secrets)" if held else "")


def execute(cmd: list[str], cwd: Path, timeout: float | None, env: Mapping[str, str], merge: bool) -> dict[str, Any]:
    if not _EXECUTION.acquire(blocking=False):
        raise AgentBusy("une commande est déjà en cours")
    stop = threading.Event()
    is_ai = _is_ai_run(cmd)
    # Une passe de conception en lecture seule n'est pas censée modifier les
    # fichiers : le détecteur « aucun fichier modifié » la tuerait à tort après
    # 300 s, même si le planner est encore en train de raisonner. Le marqueur est
    # fourni uniquement par design_review ; le timeout absolu de la requête reste
    # inchangé et continue de borner cette exception.
    request_env = dict(env)
    design_readonly = (is_ai and request_env.pop("PIPELINE_DESIGN_READONLY", "").strip().lower()
                       in {"1", "true", "yes", "on"})
    stall = _env_float("AGENT_AI_STALL_SEC", DEFAULT_AI_STALL_SEC) if is_ai and not design_readonly else 0.0
    if design_readonly:
        logger.info("[agent] garde d'inactivité fichier désactivée pour la conception en lecture seule ; "
                    "timeout absolu conservé (%s s)", int(timeout) if timeout else "service")
    flutter_limit = _env_float("AGENT_FLUTTER_TEST_MAX_SEC", DEFAULT_FLUTTER_TEST_MAX_SEC)
    quiet = _env_float("AGENT_AI_QUIET_SEC", DEFAULT_AI_QUIET_SEC)
    dev = devmode.enabled()

    def _beat() -> None:
        """Toutes les HEARTBEAT_SEC : durée, octets reçus, processus (nom:état) ; applique le chien de garde
        `flutter test` et, pour `opencode run`, la garde d'inactivité (ni fichier modifié depuis AGENT_AI_STALL_SEC
        secondes NI sortie depuis AGENT_AI_QUIET_SEC secondes). Exception : une passe de conception marquée
        lecture seule est bornée par son timeout absolu, pas par l'absence attendue de changements Git."""
        started = time.monotonic()
        last_fp = _repo_fingerprint(cwd) if stall > 0 else None
        last_change = last_out_change = started
        last_total = 0
        while not stop.wait(HEARTBEAT_SEC):
            _kill_stuck_flutter_tests(flutter_limit)
            now = time.monotonic()
            out, err = _ACTIVE.get("out"), _ACTIVE.get("err")
            total = getattr(out, "total", 0)
            if total != last_total:
                last_total, last_out_change = total, now
            logger.info("[agent] en cours depuis %d s : sortie=%s o, erreur=%s o ; processus : %s",
                        int(now - started), getattr(out, "total", "?"),
                        getattr(err, "total", "fusionnée"), _descendants())
            if dev:
                logger.info("[agent][DEV] dernière sortie : %s", _output_tail(out) or "(rien reçu)")
            if stall <= 0:
                continue
            fingerprint = _repo_fingerprint(cwd)
            if fingerprint is None or fingerprint != last_fp:
                # git inutilisable (None) : on ne sait PAS si des fichiers changent, donc jamais d'inactivité conclue.
                last_fp, last_change = fingerprint, now
            if now - last_change >= stall and (quiet <= 0 or now - last_out_change >= quiet):
                reason = (f"opencode inactif : aucun fichier modifié depuis {int(now - last_change)} s et aucune "
                          f"sortie depuis {int(now - last_out_change)} s : arrêt pour nouvelle tentative")
                logger.warning("[agent] %s", reason)
                _ACTIVE["killed"] = reason
                _kill_descendants()
                last_change = last_out_change = now   # laisse au pipeline le temps de relancer

    beat = threading.Thread(target=_beat, daemon=True)
    beat.start()
    try:
        return _execute(cmd, cwd, timeout, request_env, merge)
    finally:
        stop.set()
        beat.join(timeout=5)   # pas de fil de surveillance résiduel d'une commande à l'autre
        _ACTIVE.clear()
        _EXECUTION.release()


def child_environment(
    base: Mapping[str, str], request: Mapping[str, str], command: str = "opencode",
) -> dict[str, str]:
    """Environnement du processus enfant (lot 73).

    Base : environnement du SERVICE agent — posé par le compose et .env.agent
    (opérateur, déjà minimal, aucun secret du pipeline : refus au démarrage). Les
    clés de fournisseurs IA légitimes du service doivent atteindre opencode, la
    liste blanche (untrusted_env) ne s'applique donc PAS à cette base.

    Lot 97 : c'est aussi vrai pour PATH et HOME du service. Sans PATH, l'exec
    d'un nom nu (`opencode`, `npm`, `node`) ne cherche que /bin:/usr/bin
    (os.defpath) — l'image installe opencode et npm dans /usr/local/bin : chaque
    commande de l'agent mourait en 127 dès que le filet cgroup laisserait passer
    (le refus 126 du lot 84 masquait ce 127 jamais atteint). PATH et HOME sont
    posés par le compose (même confiance que les clés IA du service) : ils
    passent DEPUIS LA BASE, et restent INJECTABLES PAR PERSONNE — une requête
    qui les porte est ignorée (is_denied_env), la valeur ne vient que du
    service. Tout le reste du filtre reste intégral : LD_*, GIT_*, BASH_ENV,
    PYTHONPATH, NODE_OPTIONS... refusés même de la base ; secrets exclus des
    DEUX côtés (second rempart lot 73, même si un appel direct contournait
    validate_request)."""
    secrets = (*SECRET_ENV_VARS, *INTERNAL_SECRET_ENV_VARS)
    is_opencode = Path(command).name == "opencode"
    child = {key: value for key, value in base.items()
             if not is_denied_env(key) and key not in secrets
             and (is_opencode or not _model_secret_or_config(key))}
    for name in ("PATH", "HOME"):   # lot 97 : du SERVICE seulement, jamais de la requête
        if name in base:
            child[name] = base[name]
    for key, value in request.items():
        if is_denied_env(key) or key in secrets:
            continue
        if not is_opencode and _model_secret_or_config(key):
            continue
        child[key] = value
    return child


def _execute(cmd: list[str], cwd: Path, timeout: float | None, env: Mapping[str, str], merge: bool) -> dict[str, Any]:
    child = child_environment(os.environ, env, cmd[0])
    out = _OutputTail(env)
    try:
        err = None if merge else _OutputTail(env)
    except BaseException:
        out.finish()
        raise
    _ACTIVE["out"], _ACTIVE["err"] = out, err
    result: dict[str, Any] = {"returncode": 0, "timed_out": False, "not_found": False}
    error = ""
    try:
        # Lot 84 (bloquant sécurité n°4) : le cgroup est OBLIGATOIRE pour toute
        # commande exécutée par le service agent. Indisponible/désactivé avec
        # PIPELINE_CGROUP_REQUIRED=true (défaut) : CgroupRequiredError (OSError)
        # → returncode 126 + message, la commande n'a JAMAIS été lancée.
        proc = run_in_process_group(
            cmd, cwd=cwd, timeout=timeout if timeout is not None else MAX_TIMEOUT_SEC,
            require_cgroup=True,
            stdin=subprocess.DEVNULL, stdout=out.write_fd,
            stderr=subprocess.STDOUT if merge else err.write_fd if err is not None else subprocess.DEVNULL,
            env=child,
        )
        result["returncode"] = proc.returncode
    except subprocess.TimeoutExpired:
        result.update(returncode=124, timed_out=True)
    except FileNotFoundError as exc:
        result.update(returncode=127, not_found=True)
        # Lot 97 : un nom nu se résout dans le PATH DE L'ENFANT — le nommer rend
        # un 127 diagnostiquable (binaire réellement absent du conteneur, ou
        # PATH de l'enfant amputé) au lieu d'un « No such file or directory » brut.
        error = f"{exc} — PATH de l'enfant : {child.get('PATH') or 'VIDE'}"
    except OSError as exc:
        result["returncode"] = 126
        error = str(exc)
        # La commande n'a JAMAIS été lancée (cgroup délégué absent, droits...) : la cause doit se lire dans
        # les logs du service ET dans le log de la tâche, pas se déduire d'un « aucun changement ».
        logger.error("[agent] commande NON lancée (code 126) : %s — %s", cmd[0], error)
    finally:
        try:
            out.finish()
        finally:
            if err is not None:
                err.finish()
    killed = _ACTIVE.get("killed")
    if killed and not error:
        error = f"[agent] {killed}"   # le pipeline l'écrit dans le log de la tâche, préfixé [AGENT]
    capture_error = out.error or (err.error if err is not None else None)
    if capture_error:
        result["returncode"] = 126
        error = f"capture impossible : {capture_error}"
    result.update(
        stdout=out.text(), stderr=redact_known(error, os.environ, env) if error else (err.text() if err is not None else ""),
        stdout_truncated=out.total > MAX_OUTPUT,
        stderr_truncated=err is not None and err.total > MAX_OUTPUT,
    )
    return result


class _Handler(BaseHTTPRequestHandler):
    token = ""
    root = Path("/data")
    server_version = "opencode-agent/2"

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(getattr(self.server, "read_timeout", DEFAULT_READ_TIMEOUT))
        self._read_guard = threading.Lock()
        self._reading = True
        self._expired = False
        self._deadline = time.monotonic() + getattr(self.server, "request_deadline", DEFAULT_REQUEST_DEADLINE)
        self._timer = threading.Timer(max(0, self._deadline - time.monotonic()), self._expire_read)
        self._timer.daemon = True
        self._timer.start()

    def _expire_read(self) -> None:
        # Verrou partagé avec _read_complete : pas de shutdown tardif en pleine exécution.
        with self._read_guard:
            if not self._reading:
                return
            self._expired = True
            try:
                self.connection.shutdown(socket.SHUT_RD)
            except OSError:
                pass

    def _read_complete(self) -> bool:
        with self._read_guard:
            self._reading = False
            self._timer.cancel()
            allowed = not self._expired and time.monotonic() < self._deadline
        self.connection.settimeout(getattr(self.server, "write_timeout", DEFAULT_WRITE_TIMEOUT))
        return allowed

    def finish(self) -> None:
        self._timer.cancel()
        with self._read_guard:
            self._reading = False
        try:
            super().finish()
        except OSError:
            pass

    def _reply(self, code: int, obj: dict[str, Any]) -> None:
        # Refus précoces : annuler aussi le timer et borner la réponse.
        self._read_complete()
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if code == 503:
            self.send_header("Retry-After", "1")
        self.close_connection = True
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            # Client déconnecté/non lecteur : aucune nouvelle exécution ni fuite de slot.
            self.close_connection = True

    def _authorized(self) -> bool:
        got = self.headers.get("Authorization", "").encode("utf-8")
        return bool(self.token) and hmac.compare_digest(got, f"Bearer {self.token}".encode())

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/health":
            return self._reply(404, {"error": "inconnu"})
        if not self._authorized():
            return self._reply(401, {"error": "jeton invalide"})
        if not self._read_complete():
            return self._reply(408, {"error": "délai de lecture dépassé"})
        tool_names = {"opencode", "npm", "npx", "node", "mvn", "gradle", "java", "chromium", "flutter", "dart", "python3",
                      "php", "dotnet", "go", "cargo", "rustc", "ruby", "bundle", "semgrep", "trivy"}
        tools = {name: shutil.which(name) is not None for name in tool_names}
        browser = os.environ.get("CHROME_BIN", "").strip()
        tools["chromium"] = bool(
            (browser and shutil.which(browser)) or tools["chromium"]
            or any(shutil.which(name) for name in ("chromium-browser", "google-chrome", "google-chrome-stable")))
        self._reply(200, {
            "ok": True, "secrets": present_secrets(), "commands": sorted(ALLOWED_COMMANDS),
            # Lot 94 : contrat v3 — l'état du confinement cgroup fait partie du
            # contrat (le précontrôle refusera un service v2 : image et contrat
            # avancent ensemble, aucun run sur un filet non vérifié).
            "protocol": 3, "workspace_root": str(self.root), "tools": tools,
            "cgroup": cgroup_health(),
            "single_execution": True, "busy": _EXECUTION.locked(),
            "max_connections": getattr(self.server, "max_connections", DEFAULT_CONNECTIONS),
            "read_timeout_sec": getattr(self.server, "read_timeout", DEFAULT_READ_TIMEOUT),
            "request_deadline_sec": getattr(self.server, "request_deadline", DEFAULT_REQUEST_DEADLINE),
            "write_timeout_sec": getattr(self.server, "write_timeout", DEFAULT_WRITE_TIMEOUT),
        })

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/run":
            return self._reply(404, {"error": "inconnu"})
        if not self._authorized():
            return self._reply(401, {"error": "jeton invalide"})
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit()
                or self.headers.get("Transfer-Encoding")):
            return self._reply(400, {"error": "Content-Length invalide"})
        try:
            length = int(lengths[0])
        except ValueError:
            return self._reply(400, {"error": "Content-Length invalide"})
        if length <= 0 or length > MAX_BODY:
            return self._reply(413, {"error": "requête trop grande ou vide"})
        try:
            body = self.rfile.read(length)
            if not self._read_complete():
                return self._reply(408, {"error": "délai de lecture dépassé"})
            if len(body) != length:
                return self._reply(400, {"error": "corps incomplet"})
            cmd, cwd, timeout, env, merge = validate_request(json.loads(body), self.root)
        except (TimeoutError, OSError):
            self._read_complete()
            return self._reply(408, {"error": "délai de lecture dépassé"})
        except (BadRequest, ValueError) as exc:
            logger.warning("[agent] requête refusée : %s", exc)
            return self._reply(400, {"error": str(exc)})
        logger.info("[agent] %s (cwd=%s, timeout=%s)", cmd[0], cwd, timeout)
        shown = " ".join(cmd) if devmode.enabled() else " ".join(cmd[:6])[:160]
        logger.info("[agent] début : %s", redact_known(shown, os.environ, env))
        t_start = time.monotonic()
        try:
            result = execute(cmd, cwd, timeout, env, merge)
        except AgentBusy:
            return self._reply(503, {"error": "une commande est déjà en cours ; aucune commande mise en attente"})
        logger.info("[agent] fin : %s -> code %s en %.1f s", cmd[0], result.get("returncode"),
                    time.monotonic() - t_start)
        self._reply(200, result)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.debug("[agent] " + format, *args)


def main(environ: Mapping[str, str] | None = None) -> None:
    env = os.environ if environ is None else environ
    from .logging_setup import configure_logging
    from .runtime_guard import require_v1
    try:
        require_v1(env)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    configure_logging()
    token = env.get(TOKEN_ENV, "")
    if len(token) < MIN_TOKEN_LEN:
        raise SystemExit(f"{TOKEN_ENV} absent ou trop court ({MIN_TOKEN_LEN} caractères minimum).")
    if env.get("AGENT_ROLE", "").strip() not in ("", "scanner"):
        raise SystemExit("AGENT_ROLE invalide (attendu : vide ou « scanner »).")
    secrets = present_secrets(env)
    if secrets:
        raise SystemExit(f"Refus de démarrer : {', '.join(secrets)} présent(s) dans le conteneur agent.")
    # Le parent conserve les cles des fournisseurs. Refuser /proc/PID/environ
    # aux autres processus du meme UID avant d'accepter les requetes.
    if not deny_proc_inspection():
        raise SystemExit("Refus de demarrer l'agent : protection /proc indisponible.")
    limits = server_limits(env)
    host, _, port = env.get("AGENT_LISTEN", "0.0.0.0:8765").rpartition(":")
    _Handler.token, _Handler.root = token, workspace_root(env)
    enable_subreaper()
    logger.info("[agent] écoute sur %s:%s (racine %s)", host or "0.0.0.0", port, _Handler.root)
    etat = cgroup_health(env)
    if etat["required"] and not etat["ready"]:
        # Lot 94 : la cause du refus fermé à venir (toute commande → 126) est
        # annoncée au démarrage, dans les logs du conteneur agent eux-mêmes —
        # l'opérateur voit le geste à faire avant même le premier run.
        logger.warning(
            "[agent] confinement cgroup indisponible : TOUTE commande sera refusée "
            "(lot 84, échec fermé) — %s", etat["detail"])
    elif not etat["required"]:
        logger.warning(
            "[agent] PIPELINE_CGROUP_REQUIRED=false : commandes lancées sans filet cgroup "
            "(décision explicite de l'opérateur, filet limité à killpg+subreaper)")
    with LimitedHTTPServer((host or "0.0.0.0", int(port)), _Handler, limits) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
