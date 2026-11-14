"""Précontrôle obligatoire de main : aucune commande IA, aucun changement de dépôt.
Seules des sondes temporaires privées dans data/logs/state sont créées/supprimées.
Le contrôle ne réserve ni GitLab ni le service d'exécution.
"""
from __future__ import annotations

import fcntl
import logging
import math
import os
import re
import shutil
import stat
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from . import agent_runner, env_flags
from .bounded_log import output_limits
from .config import Config
from .config_check import (
    _TOOLS_BY_REPO_TYPE,
    CheckResult,
    _find_chromium,
    check_agentshield,
    check_egress,
    check_env_secrets,
    check_external_tracker,
    check_models_configured,
    check_profile_enforcement,
    check_protection_posture,
    check_repo_types,
    check_secret_scan,
    check_security_profile,
    check_task_e2e,
    check_timeouts,
)
from .egress import proxy_host_port
from .git_ops import redact_text, run, unsafe_git_config_keys
from .hardening import untrusted_env
from .opencode_runner import probe_model
from .output_redaction import known_values, redact_known
from .task_e2e import chromium_probe_command

logger = logging.getLogger(__name__)
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _failed(results: list[CheckResult]) -> bool:
    return any(not r.ok and r.critical for r in results)


def _probe(root: Path, *, lock: bool = False) -> None:
    """Nom aléatoire, O_EXCL via mkstemp, mode0600, pas de nom fixe écrasable."""
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or root.resolve() != root.absolute():
        raise OSError("dossier de sonde lié")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    name = ".startup-" + uuid.uuid4().hex
    fd = None
    created = False
    try:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory)
        created = True
        os.write(fd, b"probe")
        os.fsync(fd)
        if lock:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        if fd is not None:
            os.close(fd)
        try:
            if created:
                os.unlink(name, dir_fd=directory)
        finally:
            os.close(directory)



def check_paths(config: Config, remote: bool) -> list[CheckResult]:
    results = []
    data, state = config.data_dir.absolute(), config.state_root.absolute()
    if data.resolve() != data or state.resolve() != state:
        return [CheckResult("Volumes data/state", False, "racine liée ou chemin non canonique")]
    names = config.repo_names()
    if not names or len(set(names)) != len(names):
        return [CheckResult("Repos configurés", False, "liste vide ou doublons")]
    for name in names:
        path = data / name
        if not _NAME.fullmatch(name) or name in (".", "..") or path.is_symlink() or path.resolve() != path:
            results.append(CheckResult("Confinement des repos", False, "nom ou chemin de repo refusé"))
        elif not path.is_dir():
            results.append(CheckResult(f"Repo {name}", False, "dossier absent"))
        elif state == path or path in state.parents:
            results.append(CheckResult("État protégé", False, "STATE_DIR est dans un dépôt"))
    if remote and (state == data or data in state.parents or state in data.parents):
        results.append(CheckResult("État protégé", False, "avec service agent, STATE_DIR et DATA_DIR doivent être disjoints"))
    if _failed(results):
        return results
    for path in (config.lock_file, config.heartbeat_file, config.history_file, config.rejected_issues_file,
                 Path(str(config.history_file) + ".lock")):
        if path.is_symlink():
            results.append(CheckResult("Fichier d'état", False, "lien symbolique refusé"))
        elif path.exists():
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
                try:
                    info = os.fstat(fd)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise OSError("type refusé")
                finally:
                    os.close(fd)
            except OSError:
                results.append(CheckResult("Fichier d'état", False, "non régulier, lié ou droits insuffisants"))
    if _failed(results):
        return results
    for label, root, lock in (("DATA_DIR", data, False), ("STATE_DIR/flock", state, True),
                               ("LOG_DIR", config.log_dir.absolute(), False)):
        try:
            _probe(root, lock=lock)
            results.append(CheckResult(label, True, "sonde écriture/fsync supprimée"))
        except OSError:
            results.append(CheckResult(label, False, "sonde privée refusée : droits, lien, disque ou verrou"))
    return results


def _required_tools(config: Config) -> set[str]:
    tools = {"opencode"}
    for repo in config.repos:
        tools.update(_TOOLS_BY_REPO_TYPE.get(repo.type, ()))
    if config.task_e2e_enabled:
        tools.update(("node", "npx"))
    return tools


def check_execution(config: Config) -> list[CheckResult]:
    remote = agent_runner.agent_url()
    results = [CheckResult("Git pipeline", shutil.which("git") is not None)]
    needed = _required_tools(config)
    if not remote:
        for tool in sorted(needed):
            found = _find_chromium() if tool == "chromium" else shutil.which(tool)
            results.append(CheckResult(f"Outil local {tool}", bool(found), "présent" if found else "absent"))
        return results
    parsed = urlsplit(remote)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        return [CheckResult("Service d'exécution", False, "URL invalide (sans identifiants/query/fragment)")]
    if len(os.environ.get(agent_runner.TOKEN_ENV, "")) < 32:
        return [CheckResult("Service d'exécution", False, "AGENT_RUNNER_TOKEN absent ou trop court")]
    try:
        info = agent_runner.health()
        valid = (info.get("ok") is True and info.get("protocol") == 3
                 and info.get("single_execution") is True and info.get("secrets") == []
                 and info.get("workspace_root") == str(config.data_dir.resolve()))
        count = info.get("max_connections")
        valid = valid and type(count) is int and 2 <= count <= 64
        for key in ("read_timeout_sec", "request_deadline_sec", "write_timeout_sec"):
            value = info.get(key)
            valid = valid and isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 < value <= 300
        tools = info.get("tools")
        valid = valid and isinstance(tools, dict) and all(tools.get(t) is True for t in needed)
        if not valid:
            return [CheckResult("Service d'exécution", False,
                                "contrat v3, isolation, volumes, limites ou outils invalides")]
        # Lot 94 : l'état du filet cgroup fait partie du contrat — un service qui
        # refusera TOUTE commande (délégation manquante, lot 84) refuse le run ICI,
        # avec le geste à faire, au lieu d'une première tâche muette (exit 126,
        # extrait vide — repro lot 94). PIPELINE_CGROUP_REQUIRED=false côté service :
        # décision explicite de l'opérateur → avertissement non bloquant.
        cgroup = info.get("cgroup")
        if not (isinstance(cgroup, dict) and type(cgroup.get("ready")) is bool
                and type(cgroup.get("required")) is bool
                and isinstance(cgroup.get("detail"), str) and cgroup["detail"]):
            return [CheckResult("Service d'exécution", False,
                                "contrat v3 attendu : état du confinement cgroup absent ou mal formé")]
        results.append(CheckResult("Service d'exécution", True, "contrat v3, même DATA_DIR, outils disponibles"))
        if cgroup["required"] and not cgroup["ready"]:
            results.append(CheckResult("Confinement cgroup (service agent)", False, cgroup["detail"]))
        elif not cgroup["required"]:
            results.append(CheckResult("Confinement cgroup (service agent)", cgroup["ready"],
                                       cgroup["detail"], critical=False))
        else:
            results.append(CheckResult("Confinement cgroup (service agent)", True, cgroup["detail"], critical=False))
        if info.get("busy"):
            results.append(CheckResult("Service occupé", False, "aucun run lancé ; réessayer après la commande"))
    except (OSError, ValueError, TypeError):
        results.append(CheckResult("Service d'exécution", False, "service inaccessible ou réponse invalide"))
    return results


def check_git_repos(config: Config) -> list[CheckResult]:
    results = []
    for repo in config.repos:
        path = config.data_dir / repo.name
        try:
            keys = unsafe_git_config_keys(path)
            if keys:
                results.append(CheckResult(f"Git {repo.name}", False, "configuration Git refusée"))
                continue
            top = run(["git", "-c", f"safe.directory={path.resolve()}", "rev-parse", "--show-toplevel"],
                      cwd=path, may_fail=True, timeout=min(config.git_timeout_sec, 10))
            ok = top.ok and Path(top.stdout.strip()).resolve() == path.resolve()
            results.append(CheckResult(f"Git {repo.name}", ok, "racine vérifiée" if ok else "racine Git invalide"))
        except (OSError, ValueError, RuntimeError):
            results.append(CheckResult(f"Git {repo.name}", False, "dépôt illisible"))
    return results


def check_gitlab_readonly(config: Config) -> list[CheckResult]:
    if not config.needs_gitlab:
        return []
    if not config.gitlab_token:
        return [CheckResult("Accès GitLab", False, "GITLAB_TOKEN absent")]
    jira = config.issue_tracker != "gitlab"   # issues hors GitLab (Jira ou GitHub) : pas de projet de tâches GitLab
    if not jira and not config.tasks_project.strip():
        return [CheckResult("Accès GitLab", False, "TASKS_PROJECT absent")]
    results = []
    # Issues sur Jira : le projet de tâches n'est pas un projet GitLab (voir check_jira_readonly).
    for label, path in (("GitLab token", "/user"),) if jira else (("GitLab token", "/user"),
                         ("GitLab projet", "/projects/" + quote(config.tasks_project, safe=""))):
        try:
            with requests.get(config.gitlab_api_url + path, headers={"PRIVATE-TOKEN": config.gitlab_token},
                              timeout=(3, 10), allow_redirects=False, stream=True) as response:
                ok = response.status_code == 200
                # Aucun corps/exception distant rendu dans les logs de précontrôle.
                results.append(CheckResult(label, ok, f"HTTP {response.status_code}"))
                if not ok:
                    break
        except requests.RequestException:
            results.append(CheckResult(label, False, "connexion/TLS/timeout refusé"))
            break
    return results


def check_jira_readonly(config: Config) -> list[CheckResult]:
    """Issues sur Jira : compte du token puis projet, en lecture seule ; aucun corps distant dans les logs."""
    if not (config.jira_url and config.jira_project and config.jira_token):
        return [CheckResult("Accès Jira", False, "JIRA_URL, JIRA_PROJECT ou JIRA_TOKEN absent")]
    try:
        from .jira_client import JiraClient
        client = JiraClient(config.jira_url, config.jira_project, config.jira_token, config.jira_email)
    except ValueError as exc:
        return [CheckResult("Accès Jira", False, str(exc))]
    results = []
    for label, path in (("Jira compte", "/rest/api/2/myself"),
                         ("Jira projet", "/rest/api/2/project/" + quote(config.jira_project, safe=""))):
        try:
            response = client._request("get", path, timeout=(3, 10))
            ok = response.status_code == 200
            results.append(CheckResult(label, ok, f"HTTP {response.status_code}"))
            if not ok:
                break
        except Exception:  # noqa: BLE001
            results.append(CheckResult(label, False, "connexion/TLS/timeout refusé"))
            break
    return results


def check_github_issues_readonly(config: Config) -> list[CheckResult]:
    """Issues sur GitHub : compte du token puis dépôt d'issues, en lecture seule ; aucun corps distant dans les logs."""
    if not (config.github_issues_repo and config.github_token):
        return [CheckResult("Accès GitHub (issues)", False, "GITHUB_ISSUES_REPO ou GITHUB_TOKEN absent")]
    try:
        from .github_issues import GitHubIssues
        client = GitHubIssues(config.github_token, config.github_issues_repo)
    except ValueError as exc:
        return [CheckResult("Accès GitHub (issues)", False, str(exc))]
    results = []
    for label, path in (("GitHub compte", "/user"), ("GitHub dépôt d'issues", client._base)):
        try:
            response = client._request("get", path, timeout=(3, 10))
            ok = response.status_code == 200
            results.append(CheckResult(label, ok, f"HTTP {response.status_code}"))
            if not ok:
                break
        except Exception:  # noqa: BLE001
            results.append(CheckResult(label, False, "connexion/TLS/timeout refusé"))
            break
    return results


def check_opencode_version(config: Config) -> CheckResult:
    """Lot 37 : version d'opencode quand un modèle « opencode/… » est utilisé — le binaire
    qui exécute ces modèles, et une version cassée/absente échouerait silencieusement au
    premier appel. Non critique : la présence de l'outil est déjà validée ailleurs (check
    « Outil local opencode », contrat du service agent).

    Run réel #19 : en mode agent (AGENT_RUNNER_URL posé), ce sont les binaires du SERVICE
    AGENT qui exécutent les modèles — sonder le binaire LOCAL du conteneur pipeline (sans
    identifiants ni config opencode, jamais utilisé pour une tâche) produisait un faux
    négatif à chaque démarrage. La sonde interroge donc le service agent dans ce mode."""
    label = "Version d'opencode"
    models = {config.model_dev, config.model_fix, config.model_branche} | {
        m for m in (config.ecc_model, config.ecc_model_security, config.ecc_model_review,
                    config.ecc_model_commit_message, config.ecc_model_build_fix) if m
    }
    opencode_models = sorted(m.strip() for m in models if m and m.strip().startswith("opencode/"))
    if not opencode_models:
        return CheckResult(label, True, "aucun modèle opencode/* configuré — contrôle non applicable", critical=False)
    detail_models = f"modèles : {', '.join(opencode_models)}"
    if agent_runner.agent_url():
        try:
            proc = agent_runner.run_remote(["opencode", "--version"], cwd=config.data_dir,
                                           timeout=30, capture_output=True, text=True)
        except (OSError, ValueError) as exc:  # FileNotFoundError incluse (binaire absent du service)
            detail = str(exc)[:150].replace("\n", " ")
            return CheckResult(label, False, f"sonde via le service agent impossible : {detail} — {detail_models}",
                               critical=False)
        version = ((proc.stdout or "").strip() or (proc.stderr or "").strip())[:100]
        if proc.returncode != 0 or not version:
            return CheckResult(label, False,
                               f"« opencode --version » en échec dans le service agent "
                               f"(code {proc.returncode}, sortie : {version or 'vide'}) — {detail_models}",
                               critical=False)
        return CheckResult(label, True, f"{version} (service agent) — {detail_models}", critical=False)
    if shutil.which("opencode") is None:
        return CheckResult(label, False, f"binaire opencode introuvable ({detail_models})", critical=False)
    res = run(["opencode", "--version"], cwd=Path.cwd(), may_fail=True, timeout=30)
    version = ((res.stdout or "").strip() or (res.stderr or "").strip())[:100]
    if not res.ok or not version:
        # Détail enrichi (code + extrait de sortie) : au run #19, « en échec » sans aucune
        # cause rendait le précontrôle indiagnosable.
        return CheckResult(label, False,
                           f"« opencode --version » en échec (code {res.exit_code}, "
                           f"sortie : {version or 'vide'}) — {detail_models}", critical=False)
    return CheckResult(label, True, f"{version} — {detail_models}", critical=False)


def _env_seconds(name: str, default: int, minimum: int) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


def check_model_probe(config: Config) -> CheckResult:
    """Lot 37 : sonde de modèle OPTIONNELLE (MODEL_PROBE_ENABLED=true) — un appel minimal
    (« réponds OK ») vérifie que le provider répond avant de lancer des tâches longues.
    Non critique : un modèle instable ne doit pas empêcher le run de tenter sa chance."""
    label = "Sonde de modèle (MODEL_PROBE_ENABLED)"
    # Lot 67 : lecture stricte env_flags (dialecte 1/true/yes/on) — « on » lance
    # réellement la sonde et une valeur malformée a déjà été refusée par Config().
    if not env_flags.env_bool("MODEL_PROBE_ENABLED", False):
        return CheckResult(label, True, "désactivée — aucun appel IA au démarrage", critical=False)
    timeout = _env_seconds("MODEL_PROBE_TIMEOUT_SEC", 90, 10)
    ok, detail = probe_model(config.model_dev, timeout=timeout)
    return CheckResult(label, ok, detail, critical=False)


def check_chromium_probe(config: Config) -> list[CheckResult]:
    """Lot 37 : lancement RÉEL de Chromium par Playwright (opt-in CHROMIUM_PROBE_ENABLED=true),
    un check par repo Angular : la présence du binaire ne détecte ni un sandbox cassé, ni un
    /dev/shm saturé, ni des dépendances système manquantes — un lancement, si. Non critique :
    le résultat E2E réel reste porté par les exécutions de tâche."""
    label = "Sonde Chromium (Playwright)"
    # Lot 67 : lecture stricte env_flags (dialecte 1/true/yes/on) — « on » lance
    # réellement la sonde et une valeur malformée a déjà été refusée par Config().
    if not env_flags.env_bool("CHROMIUM_PROBE_ENABLED", False):
        return [CheckResult(label, True, "désactivée (CHROMIUM_PROBE_ENABLED=1/true/yes/on pour l'activer)", critical=False)]
    results = []
    timeout = _env_seconds("CHROMIUM_PROBE_TIMEOUT_SEC", 120, 30)
    for repo in config.repos:
        if repo.type != "angular":
            continue
        repo_dir = config.data_dir / repo.name
        try:
            probe = run(chromium_probe_command(), cwd=repo_dir, may_fail=True, timeout=timeout,
                        env=untrusted_env())
        except (OSError, ValueError) as exc:
            results.append(CheckResult(f"{label} — {repo.name}", False,
                                       f"{type(exc).__name__}: {exc}", critical=False))
            continue
        version = (probe.stdout or "").strip()
        ok = probe.ok and "CHROMIUM_OK" in version
        lines = version.splitlines() if version else (probe.stderr or "").strip().splitlines()
        detail = lines[0][:160] if lines else "sortie vide"
        results.append(CheckResult(f"{label} — {repo.name}", ok, redact_text(detail), critical=False))
    if not results:
        return [CheckResult(label, True, "aucun repo Angular — sonde non applicable", critical=False)]
    return results


def startup_checks(config: Config, gitlab_checks: bool = True) -> list[CheckResult]:
    """gitlab_checks=False (lot interne 49, L41-0) : exécution d'une tâche fichier
    en livraison locale — GITLAB_TOKEN n'est pas requis (dépôts déjà clonés), le
    sondage lecture-seul de l'API GitLab n'a donc pas de sens et ne bloque pas.

    Lot 50 : l'application du profil de sécurité (SECURITY_PROFILE) passe AVANT
    tout le reste — aucune sonde, aucun accès GitLab, aucune mutation n'a lieu
    si la configuration contredit le profil exigé. Purement local : aucun appel
    réseau dans cette validation."""
    results = list(check_profile_enforcement(config, gitlab_authors=gitlab_checks))
    results.extend([check_models_configured(config), check_timeouts(config), check_repo_types(config)])
    try:
        # Lot 83 (B018) : sondes de lecture explicites — les propriétés
        # gitlab_base_url/gitlab_api_url valident l'URL (ValueError attendue) ;
        # l'affectation à _ documente l'intention sans expression jetable.
        _ = config.gitlab_base_url
        _ = config.gitlab_api_url
        output_limits()
        known_values(os.environ)
        results.append(CheckResult("Plafonds de sortie", True))
    except ValueError:
        results.append(CheckResult("Configuration/plafonds", False, "valeur invalide"))
    if agent_runner.agent_url() and max(config.timeout_dev_sec, config.timeout_test_sec,
                                       config.ecc_secondary_timeout_sec) > 86400:
        results.append(CheckResult("Timeout distant", False, "maximum service agent 86400 s"))
    if config.egress_proxy_required:
        from .egress import proxy_url
        url = proxy_url()
        if not url:
            results.append(CheckResult(
                "Proxy requis", False,
                "aucun HTTPS_PROXY : l'IA aurait un accès Internet complet "
                "(README « Réseau sortant filtré », make run-egress)"))
        else:
            # Lot 76 : la présence du réglage n'est plus le verdict — le proxy
            # est réellement INTERROGÉ plus bas (check_egress, après l'exécution).
            # Avant : « présence de configuration uniquement » — un proxy mort,
            # non filtrant ou mal branché passait le précontrôle. Détail sans
            # identifiants : hôte:port seulement (l'URL peut contenir user:pass).
            host, port = proxy_host_port(url)
            results.append(CheckResult("Proxy requis", True,
                                       f"{host}:{port} — sondes réelles plus loin dans le précontrôle"))
    # Lot 29 (R4/R5) : avertissements bruyants à chaque démarrage — variables d'env
    # ressemblant à des secrets hors liste de retrait, et profil de durcissement réel.
    # Lot 50 : diagnostic des protections actives (sans valeur) après le profil.
    results.append(check_env_secrets(config))
    results.append(check_security_profile(config))
    results.append(check_protection_posture(config))
    if _failed(results):
        return results
    results.extend(check_paths(config, bool(agent_runner.agent_url())))
    if _failed(results):
        return results
    results.extend(check_execution(config))
    if config.egress_proxy_required:
        # Lot 76 : EGRESS_PROXY_REQUIRED=true — le proxy est vraiment SONDÉ au
        # démarrage : joignable, autorise GitLab, refuse un hôte hors liste
        # blanche, et Internet reste inaccessible en direct. Un proxy qui ne
        # fonctionne pas REFUSE le run (critique), au lieu d'être découvert
        # en échec par la première tâche — ou pas du tout.
        results.extend(check_egress(config))
    results.extend(check_agentshield(config))
    results.extend(check_secret_scan(config))
    results.extend(check_task_e2e(config))
    if _failed(results):
        return results
    results.extend(check_git_repos(config))
    if gitlab_checks:
        results.extend(check_external_tracker(config))
    if not _failed(results) and gitlab_checks:
        results.extend(check_gitlab_readonly(config))
        if config.issue_tracker == "jira":
            results.extend(check_jira_readonly(config))
        elif config.issue_tracker == "github":
            results.extend(check_github_issues_readonly(config))
    # Lot 37 : contrôles de démarrage complémentaires — jamais bloquants, donc en fin de
    # précontrôle (un modèle lent ou un navigateur capricieux ne doit pas refuser le run).
    results.append(check_opencode_version(config))
    results.append(check_model_probe(config))
    results.extend(check_chromium_probe(config))
    return results


def run_startup_checks(config: Config, gitlab_checks: bool = True) -> bool:
    """Fail-closed même si un check échoue de façon imprévue ; pas de bypass CLI.
    gitlab_checks=False (lot interne 49) : mode --task-file, sondage GitLab exclu."""
    try:
        results = startup_checks(config, gitlab_checks=gitlab_checks)
    except Exception as exc:
        logger.error("Précontrôle interrompu (%s) : run refusé", type(exc).__name__)
        return False
    for result in results:
        # Lot 50 : chaque détail passe par la redaction — un secret mal classé
        # (ex. collé dans ALLOWED_AUTHORS ou une variable de réglage) ne doit
        # jamais finir dans un log de précontrôle.
        detail = redact_known(result.detail, os.environ)
        if not result.ok and not result.critical:
            if detail:
                logger.warning("Précontrôle facultatif : %s — %s", result.label, detail)
            else:
                logger.warning("Précontrôle facultatif : %s", result.label)
        elif not result.ok:
            logger.error("Précontrôle : %s — %s", result.label, detail)
        else:
            logger.info("Précontrôle : %s OK", result.label)
    return not _failed(results)
