"""
Validation de la configuration avant un run réel — `python3 main.py --check-config`.

Vérifie tokens, accès GitLab/Telegram, présence des repos et des outils
nécessaires (git, opencode, npm), sans jamais exécuter la moindre tâche
OpenCode, ni créer/modifier quoi que ce soit sur GitLab ou Telegram.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from . import agent_runner, cgroups, env_flags, security_scan, statuses
from .agent_permissions import (
    agent_rules_path,
    decide,
    effective_bash_rules,
    git_write_allowed,
    permissions_enabled,
)
from .agentshield import AGENTSHIELD_BIN
from .config import Config
from .ecc import (
    BUILD_FIX_REPO_TYPES,
    ECC_BUILD_FIX_COMMAND,
    ECC_MODEL_ACTIONS,
    ECC_PLAN_COMMAND,
    ECC_REVIEW_COMMAND,
    ECC_SECURITY_COMMAND,
    ECC_TDD_COMMAND,
    VALID_HOOK_PROFILES,
    ecc_model_for,
)
from .ecc_integrity import (
    _ECC_INTEGRITY_BASELINE,
    _ecc_tree_hashes,
)
from .ecc_integrity import (
    _ECC_INTEGRITY_MAX_BYTES as _ECC_INTEGRITY_MAX_BYTES,
)
from .ecc_integrity import (
    _ECC_INTEGRITY_MAX_FILES as _ECC_INTEGRITY_MAX_FILES,
)
from .egress import direct_connection_possible, proxy_allows, proxy_host_port, proxy_url
from .git_ops import (
    _git_auth_env,
    _remote_url,
    redact_text,
    run,
    safe_git_settings,
    unsafe_git_config_keys,
)
from .hardening import (
    HARDENING_FLAGS,
    allow_extra_env_names,
    commandes_affichees,
    container_hardening,
    dropped_env_names,
    suspect_secret_env_vars,
    write_state_file,
)
from .issue_trust import parse_allowlist
from .opencode_runner import DEFAULT_EFFORT_FLAG, DEFAULT_EFFORT_VALUE
from .secret_scan import GITLEAKS_BIN, allowlist_rules
from .task_e2e import runner_path, validate_settings
from .telegram_client import redact_token
from .tests_runner import KNOWN_REPO_TYPES


@dataclass
class CheckResult:
    label: str
    ok: bool
    detail: str = ""
    # Un check "critique" en échec doit faire échouer --check-config (exit 1).
    # Un check non-critique (ex: Telegram absent) n'est qu'un avertissement :
    # le pipeline peut tourner sans notifications, mais pas sans GitLab.
    critical: bool = True


def check_gitlab_token(config: Config) -> CheckResult:
    if not config.needs_gitlab:
        return CheckResult("Token GitLab", True, "non utilisé : issues et code hors GitLab", critical=False)
    if not config.gitlab_token:
        return CheckResult("Token GitLab", False, "GITLAB_TOKEN absent")
    try:
        resp = requests.get(
            f"{config.gitlab_api_url}/user",
            headers={"PRIVATE-TOKEN": config.gitlab_token},
            timeout=10, allow_redirects=False,
        )
        if resp.status_code == 200:
            username = resp.json().get("username", "?")
            return CheckResult("Token GitLab", True, f"valide — connecté en tant que {username}")
        return CheckResult("Token GitLab", False, f"HTTP {resp.status_code} : {resp.text[:200]}")
    except requests.RequestException as exc:
        return CheckResult("Token GitLab", False, f"erreur réseau : {exc}")


def check_github(config: Config) -> list[CheckResult]:
    """Repos de code sur GitHub (GITHUB_REPOS) : déclaration cohérente, token valide, accès en écriture aux dépôts."""
    if not config.github_repos:
        return []
    from .github_client import GITHUB_API_URL, valid_project
    results: list[CheckResult] = []
    unknown = [r for r in config.github_repos if r not in config.repo_names()]
    if unknown:
        results.append(CheckResult("GitHub : GITHUB_REPOS", False,
                                   "absent de REPOS (GITLAB_REPOS) : " + ", ".join(unknown)))
    bad = [r for r in config.github_repos if not valid_project(config.github_project(r))]
    if bad:
        results.append(CheckResult("GitHub : GITHUB_OWNER", False, "propriétaire/repo invalide : " + ", ".join(bad)))
    if not config.github_token:
        results.append(CheckResult("Token GitHub", False, "GITHUB_TOKEN absent (repos GitHub : " + ", ".join(config.github_repos) + ")"))
        return results
    headers = {"Authorization": f"Bearer {config.github_token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "opencode-pipeline"}
    try:
        resp = requests.get(f"{GITHUB_API_URL}/user", headers=headers, timeout=10, allow_redirects=False)
        if resp.status_code != 200:
            results.append(CheckResult("Token GitHub", False, f"HTTP {resp.status_code}"))
            return results
        results.append(CheckResult("Token GitHub", True, f"valide — connecté en tant que {resp.json().get('login', '?')}"))
        for repo in config.github_repos:
            project = config.github_project(repo)
            if not valid_project(project):
                continue
            r = requests.get(f"{GITHUB_API_URL}/repos/{project}", headers=headers, timeout=10, allow_redirects=False)
            if r.status_code != 200:
                results.append(CheckResult(f"GitHub {project}", False, f"HTTP {r.status_code} (dépôt introuvable ou token sans accès)"))
                continue
            perms = r.json().get("permissions") or {}
            can_push = bool(perms.get("push"))
            results.append(CheckResult(f"GitHub {project}", can_push,
                                       "accès en écriture" if can_push else "lecture seule : le token doit pouvoir pousser et ouvrir des PR"))
    except requests.RequestException as exc:
        results.append(CheckResult("Token GitHub", False, f"erreur réseau : {type(exc).__name__}"))
    return results


def check_bitbucket(config: Config) -> list[CheckResult]:
    """Validation statique + accès en lecture au dépôt (l'écriture exige un essai Git/PR)."""
    if not config.bitbucket_repos:
        return []
    from .bitbucket_client import API_URL, valid_project
    results: list[CheckResult] = []
    unknown = [r for r in config.bitbucket_repos if r not in config.repo_names()]
    if unknown:
        results.append(CheckResult("Bitbucket : BITBUCKET_REPOS", False, "absents de REPOS : " + ", ".join(unknown)))
    if not config.bitbucket_workspace or any(not valid_project(config.bitbucket_project(r)) for r in config.bitbucket_repos):
        results.append(CheckResult("Bitbucket : BITBUCKET_WORKSPACE", False, "workspace/repo invalide"))
        return results
    if not config.bitbucket_token:
        results.append(CheckResult("Token Bitbucket", False, "BITBUCKET_TOKEN absent"))
        return results
    headers = {"Authorization": f"Bearer {config.bitbucket_token}", "Accept": "application/json"}
    for name in config.bitbucket_repos:
        project = config.bitbucket_project(name)
        try:
            response = requests.get(f"{API_URL}/repositories/{project}", headers=headers, timeout=10, allow_redirects=False)
            results.append(CheckResult(f"Bitbucket {project}", response.status_code == 200,
                "dépôt accessible (droits d'écriture à confirmer par push/PR)" if response.status_code == 200
                else f"HTTP {response.status_code} (dépôt ou jeton inaccessible)"))
        except requests.RequestException as exc:
            results.append(CheckResult(f"Bitbucket {project}", False, f"erreur réseau : {type(exc).__name__}"))
    return results


def check_gitea(config: Config) -> list[CheckResult]:
    """Gitea/Forgejo : vérification du serveur, compte et lecture des dépôts."""
    if not config.gitea_repos:
        return []
    from .bitbucket_client import valid_project
    results: list[CheckResult] = []
    unknown = sorted(set(config.gitea_repos) - set(config.repo_names()))
    if unknown:
        results.append(CheckResult("Gitea : GITEA_REPOS", False, "absents de REPOS : " + ", ".join(unknown)))
    if not config.gitea_url or not all(valid_project(config.gitea_project(name)) for name in config.gitea_repos):
        results.append(CheckResult("Gitea : URL/OWNER", False, "GITEA_URL/GITEA_OWNER invalides"))
        return results
    if not config.gitea_token or not config.gitea_username:
        results.append(CheckResult("Gitea : identifiants", False, "GITEA_TOKEN et GITEA_USERNAME requis"))
        return results
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", config.gitea_username):
        results.append(CheckResult("Gitea : identifiant Git", False, "GITEA_USERNAME invalide"))
        return results
    headers = {"Authorization": f"token {config.gitea_token}", "Accept": "application/json"}
    for name in config.gitea_repos:
        project = config.gitea_project(name)
        try:
            resp = requests.get(f"{config.gitea_url}/api/v1/repos/{project}", headers=headers,
                                timeout=10, allow_redirects=False)
            results.append(CheckResult(f"Gitea {project}", resp.status_code == 200,
                                       "dépôt accessible (push/PR à confirmer)" if resp.status_code == 200
                                       else f"HTTP {resp.status_code}"))
        except requests.RequestException as exc:
            results.append(CheckResult(f"Gitea {project}", False, f"réseau : {type(exc).__name__}"))
    return results


def check_azure(config: Config) -> list[CheckResult]:
    """Azure DevOps Services : validation des noms et lecture des dépôts."""
    if not config.azure_repos:
        return []
    from .azure_repos_client import valid_project_name, valid_segment
    results: list[CheckResult] = []
    unknown = sorted(set(config.azure_repos) - set(config.repo_names()))
    if unknown:
        results.append(CheckResult("Azure : AZURE_REPOS", False, "absents de REPOS : " + ", ".join(unknown)))
    if (not valid_segment(config.azure_organization) or not valid_project_name(config.azure_project)
            or not all(valid_segment(r) for r in config.azure_repos)):
        results.append(CheckResult("Azure : organisation/projet", False, "AZURE_ORGANIZATION/AZURE_PROJECT invalides"))
        return results
    if not config.azure_token:
        results.append(CheckResult("Azure : jeton", False, "AZURE_TOKEN absent"))
        return results
    from urllib.parse import quote

    from requests.auth import HTTPBasicAuth
    for name in config.azure_repos:
        url = (f"https://dev.azure.com/{quote(config.azure_organization)}/{quote(config.azure_project)}"
               f"/_apis/git/repositories/{quote(name)}?api-version=7.1")
        try:
            resp = requests.get(url, auth=HTTPBasicAuth("", config.azure_token),
                                timeout=10, allow_redirects=False)
            results.append(CheckResult(f"Azure {name}", resp.status_code == 200,
                                       "dépôt accessible (push/PR à confirmer)" if resp.status_code == 200
                                       else f"HTTP {resp.status_code}"))
        except requests.RequestException as exc:
            results.append(CheckResult(f"Azure {name}", False, f"réseau : {type(exc).__name__}"))
    return results


def check_jira(config: Config) -> list[CheckResult]:
    """ISSUE_TRACKER=jira : configuration complète, libellés de statut valides pour Jira, compte et projet accessibles."""
    if config.issue_tracker in ("gitlab", "github", "linear", "azure_boards", "trello", "asana", "clickup"):
        return []
    if config.issue_tracker != "jira":
        return [CheckResult("Tracker d'issues", False, "ISSUE_TRACKER inconnu")]
    missing = [name for name, value in (("JIRA_URL", config.jira_url), ("JIRA_PROJECT", config.jira_project),
                                        ("JIRA_TOKEN", config.jira_token)) if not value]
    if missing:
        return [CheckResult("Jira", False, ", ".join(missing) + " absent")]
    from .jira_client import JiraClient
    try:
        client = JiraClient(config.jira_url, config.jira_project, config.jira_token, config.jira_email)
    except ValueError as exc:
        return [CheckResult("Jira", False, str(exc))]
    results: list[CheckResult] = []
    spaced = [label for label in statuses.LABELS.all if any(c.isspace() for c in label)]
    if spaced:
        results.append(CheckResult("Jira : libellés de statut", False,
                                   "un label Jira ne peut pas contenir d'espace : " + ", ".join(spaced)))
    try:
        me = client._request("get", "/rest/api/2/myself", timeout=10)
        if me.status_code != 200:
            return [*results, CheckResult("Token Jira", False, f"HTTP {me.status_code}")]
        results.append(CheckResult("Token Jira", True, "valide — connecté en tant que " + (me.json().get("displayName") or "?")
                                   + (" (Cloud)" if client.cloud else " (Data Center)")))
        proj = client._request("get", "/rest/api/2/project/" + quote(config.jira_project, safe=""), timeout=10)
        results.append(CheckResult("Projet Jira", proj.status_code == 200,
                                   config.jira_project if proj.status_code == 200 else f"HTTP {proj.status_code} (clé introuvable ou sans accès)"))
    except requests.RequestException as exc:
        results.append(CheckResult("Token Jira", False, f"erreur réseau : {type(exc).__name__}"))
    return results


def check_github_issues(config: Config) -> list[CheckResult]:
    """ISSUE_TRACKER=github : dépôt d'issues valide, token valide, accès en lecture/écriture aux issues, libellés de
    statut acceptés par GitHub."""
    if config.issue_tracker != "github":
        return []
    from .github_client import valid_project
    if not valid_project(config.github_issues_repo):
        return [CheckResult("Issues GitHub", False, "GITHUB_ISSUES_REPO absent ou invalide (« propriétaire/repo » attendu)")]
    if not config.github_token:
        return [CheckResult("Issues GitHub", False, "GITHUB_TOKEN absent")]
    from .github_issues import GitHubIssues
    client = GitHubIssues(config.github_token, config.github_issues_repo)
    results: list[CheckResult] = []
    too_long = [label for label in statuses.LABELS.all if len(label) > 50]
    if too_long:
        results.append(CheckResult("Issues GitHub : libellés de statut", False,
                                   "un label GitHub fait 50 caractères au plus : " + ", ".join(too_long)))
    try:
        me = client._request("get", "/user", timeout=10)
        if me.status_code != 200:
            return [*results, CheckResult("Token GitHub (issues)", False, f"HTTP {me.status_code}")]
        results.append(CheckResult("Token GitHub (issues)", True, "valide — connecté en tant que " + str(me.json().get("login") or "?")))
        repo = client._request("get", client._base, timeout=10)
        if repo.status_code != 200:
            results.append(CheckResult("Dépôt d'issues GitHub", False,
                                       f"HTTP {repo.status_code} (dépôt introuvable ou sans accès)"))
        else:
            data = repo.json()
            perms = data.get("permissions") if isinstance(data, dict) else None
            writable = bool(isinstance(perms, dict) and (perms.get("triage") or perms.get("push")))
            if not data.get("has_issues", True):
                results.append(CheckResult("Dépôt d'issues GitHub", False, "les issues sont désactivées sur ce dépôt"))
            else:
                results.append(CheckResult("Dépôt d'issues GitHub", writable,
                                           config.github_issues_repo if writable else
                                           "droits insuffisants : le token doit pouvoir poser des labels et des commentaires (Issues en écriture)"))
    except requests.RequestException as exc:
        results.append(CheckResult("Token GitHub (issues)", False, f"erreur réseau : {type(exc).__name__}"))
    return results


def check_external_tracker(config: Config) -> list[CheckResult]:
    """Validate source strictly before any AI call, without printing credentials."""
    kind = config.issue_tracker
    if kind not in ("linear", "azure_boards", "trello", "asana", "clickup"):
        return []
    from .task_trackers import make_tracker
    try:
        make_tracker(config)  # local validation, no network calls
    except (ValueError, TypeError) as exc:
        return [CheckResult("Tracker " + kind, False, str(exc))]
    # The current GitLab provenance policy cannot be replaced by "no history".
    # An operator can explicitly opt out only in dev/test profiles; in
    # production the existing security profile refuses that opt-out.
    if config.issue_provenance_check:
        return [CheckResult("Provenance " + kind, False,
                "historique des modifications non audité : aucune tâche ne peut être exécutée avec "
                "ISSUE_PROVENANCE_CHECK=true. Utiliser GitLab/GitHub/Jira pour la production.")]
    if not config.allowed_authors:
        return [CheckResult("Auteurs " + kind, False,
                "ALLOWED_AUTHORS obligatoire pour les trackers externes")]
    if config.security_profile == "production":
        return [CheckResult("Tracker " + kind, False,
                "tracker externe en mode sans provenance interdit en production")]
    return [CheckResult("Tracker " + kind, True,
            "mode dev/test explicitement sans provenance ; auteur et empreinte du texte contrôlés")]


def check_gitlab_project(config: Config, token_ok: bool) -> CheckResult:
    if config.issue_tracker != "gitlab":
        names = {"jira": "Jira", "github": "GitHub", "linear": "Linear",
                 "azure_boards": "Azure Boards", "trello": "Trello",
                 "asana": "Asana", "clickup": "ClickUp"}
        return CheckResult("Projet GitLab (tasks_project)", True,
                           "non utilisé : issues sur " + names.get(config.issue_tracker, config.issue_tracker))
    if not token_ok:
        return CheckResult("Projet GitLab (tasks_project)", False, "ignoré (token GitLab invalide)")
    try:
        resp = requests.get(
            f"{config.gitlab_api_url}/projects/{quote(config.tasks_project, safe='')}",
            headers={"PRIVATE-TOKEN": config.gitlab_token},
            timeout=10, allow_redirects=False,
        )
        if resp.status_code == 200:
            return CheckResult("Projet GitLab (tasks_project)", True, config.tasks_project)
        if resp.status_code == 404:
            return CheckResult(
                "Projet GitLab (tasks_project)", False,
                f"introuvable ou inaccessible avec ce token : {config.tasks_project}",
            )
        return CheckResult("Projet GitLab (tasks_project)", False, f"HTTP {resp.status_code}")
    except requests.RequestException as exc:
        return CheckResult("Projet GitLab (tasks_project)", False, f"erreur réseau : {exc}")


def check_telegram_bot(config: Config) -> CheckResult:
    if not config.telegram_bot_token:
        return CheckResult(
            "Bot Telegram", False,
            "TELEGRAM_BOT_TOKEN absent — les notifications seront silencieusement ignorées",
            critical=False,
        )
    try:
        # Lot 29 (R6) : la sonde ne suit pas les redirections, comme tous les autres
        # appels réseau du pipeline — une 30x ne doit ni masquer un reverse proxy mal
        # configuré ni faire atterrir le token du bot sur une destination inattendue.
        resp = requests.get(f"https://api.telegram.org/bot{config.telegram_bot_token}/getMe",
                            timeout=10, allow_redirects=False)
        data = resp.json() if resp.ok else {}
        if resp.ok and data.get("ok"):
            username = data["result"].get("username", "?")
            return CheckResult("Bot Telegram", True, f"valide — @{username}", critical=False)
        return CheckResult("Bot Telegram", False, f"token invalide : {resp.text[:200]}", critical=False)
    except requests.RequestException as exc:
        return CheckResult(
            "Bot Telegram", False,
            f"erreur réseau : {redact_token(str(exc), config.telegram_bot_token)}", critical=False,
        )


def check_telegram_chat_id(config: Config) -> CheckResult:
    if not config.telegram_chat_id:
        return CheckResult("Chat ID Telegram", False, "TELEGRAM_CHAT_ID absent", critical=False)
    return CheckResult("Chat ID Telegram", True, config.telegram_chat_id, critical=False)



def check_notification_channels(config: Config) -> CheckResult:
    """Contrôle local des canaux facultatifs (sans jamais envoyer de message)."""
    if config.slack_webhook_url:
        try:
            url = urlsplit(config.slack_webhook_url)
            valid = (url.scheme == "https" and url.hostname == "hooks.slack.com"
                     and not url.username and not url.password and not url.port
                     and not url.query and not url.fragment
                     and url.path.startswith("/services/") and len(url.path) > len("/services/"))
        except ValueError:
            valid = False
        if not valid:
            return CheckResult("Notifications Slack/e-mail", False,
                               "SLACK_WEBHOOK_URL invalide : HTTPS hooks.slack.com/services/ requis")
    email_enabled = bool(config.resend_api_key or config.email_from or config.email_to)
    if email_enabled:
        addresses = [config.email_from, *config.email_to]
        if (not config.resend_api_key or not config.email_from or not config.email_to or
                len(config.email_to) > 10 or
                any(not v or "@" not in v or any(c in v for c in "\r\n\x00") for v in addresses)):
            return CheckResult("Notifications Slack/e-mail", False,
                               "e-mail incomplet/invalide : RESEND_API_KEY, EMAIL_FROM, EMAIL_TO requis")
    enabled = [name for name, active in (("Slack", config.slack_webhook_url),
                                         ("e-mail Resend", email_enabled)) if active]
    return CheckResult("Notifications Slack/e-mail", True,
                       ", ".join(enabled) if enabled else "désactivées", critical=False)


def check_env_secrets(config: Config) -> CheckResult:
    """Lot 29 (R4) : noms qui RESSEMBLENT à un secret. Lot 73 : la liste blanche les
    coupe par défaut — ce contrôle ne concerne plus que les noms autorisés via
    PIPELINE_AGENT_ENV_ALLOW_EXTRA (choix opérateur conscient, affiché sans valeurs).
    Avertissement bruyant — les NOMS seulement, jamais les valeurs. Réglages connus
    non secrets (SECRET_SCAN_ENABLED...) exclus via hardening.SUSPECT_ENV_EXEMPT."""
    suspects = suspect_secret_env_vars()
    if not suspects:
        return CheckResult("Variables d'env suspectes (lot 29)", True,
                           "aucune variable ressemblant à un secret hors liste de retrait", critical=False)
    return CheckResult(
        "Variables d'env suspectes (lot 29)", False,
        f"ressemblent à des secrets sans être couvertes par la liste de retrait (transmises à l'IA) : "
        f"{', '.join(suspects)} — ajoute-les à SECRET_ENV_VARS/INTERNAL_SECRET_ENV_VARS ou renomme-les",
        critical=False,
    )


def check_env_allowlist(config: Config) -> CheckResult:
    """Lot 73 : liste blanche d'environnement — visibilité de la migration. Liste les
    variables AMBIANTES qui ne passeront plus vers les sous-processus non fiables
    (l'IA, npm/mvn) : l'opérateur voit ce qui est coupé et autorise explicitement ce
    qui manque via PIPELINE_AGENT_ENV_ALLOW_EXTRA, au lieu d'un passage par défaut
    silencieux. Noms seulement, jamais de valeurs ; cap à 12 entrées."""
    dropped = dropped_env_names()
    if not dropped:
        return CheckResult("Liste blanche d'env (lot 73)", True,
                           "aucune variable hors liste blanche", critical=False)
    extra = allow_extra_env_names()
    hors_extra = [name for name in dropped if name not in extra]
    shown = ", ".join(hors_extra[:12]) + (f" (+{len(hors_extra) - 12})" if len(hors_extra) > 12 else "")
    return CheckResult(
        "Liste blanche d'env (lot 73)", True,
        f"{len(hors_extra)} variable(s) NON transmise(s) aux sous-processus non fiables : {shown} — "
        "si l'une est nécessaire (clé de fournisseur non standard, réglage d'outil), "
        "ajoutez son NOM à PIPELINE_AGENT_ENV_ALLOW_EXTRA",
        critical=False,
    )


def check_security_profile(config: Config, environ: Mapping[str, str] | None = None) -> CheckResult:
    """Lot 29 (R5) : décision produit sur le quickstart — les défauts restent non durcis
    (rétrocompatibilité, usage d'essai) mais le profil réel est AFFICHÉ à chaque
    --check-config et précontrôle, avec la variable à activer pour combler chaque manque.
    Un déploiement réel doit viser le profil complet (README « Sécurité »).

    Lot 50 : le filtrage réseau n'est déclaré acquis que si un proxy est
    RÉELLEMENT configuré dans l'environnement — un drapeau EGRESS_PROXY_REQUIRED=true
    sans HTTPS_PROXY n'est pas une restriction, et l'affichage ne doit pas le
    prétendre (l'application stricte, elle, est faite par check_profile_enforcement)."""
    gaps = []
    if not config.egress_proxy_required:
        gaps.append("réseau sortant non filtré (EGRESS_PROXY_REQUIRED=true + docker-compose.egress.yml)")
    elif proxy_url(environ) is None:
        gaps.append("EGRESS_PROXY_REQUIRED=true mais aucun HTTPS_PROXY : le filtrage n'est pas en place "
                    "(docker-compose.egress.yml)")
    if not config.ecc_agentshield_enabled:
        gaps.append("AgentShield désactivé (ECC_AGENTSHIELD_ENABLED=true)")
    if not config.allowed_authors:
        gaps.append("issues de N'IMPORTE QUEL auteur exécutées (ALLOWED_AUTHORS)")
    label = "Profil de sécurité (lot 29)"
    if not gaps:
        return CheckResult(label, True, "réseau filtré, AgentShield et ALLOWED_AUTHORS actifs", critical=False)
    return CheckResult(label, False, " ; ".join(gaps), critical=False)


# -------------------------------------------------------------------------------------
# Lot 50 : posture des protections et application du profil de sécurité
# -------------------------------------------------------------------------------------

def _protection_states(config: Config, environ: Mapping[str, str] | None = None) -> dict[str, bool]:
    """État réel des protections du pipeline, par clé stable.

    Une protection n'est active que si elle l'est RÉELLEMENT : le filtrage
    réseau exige EGRESS_PROXY_REQUIRED=true ET un proxy effectivement présent
    dans l'environnement — le drapeau seul ne prouve rien (aucun compose, aucune
    restriction). AgentShield exige le scan ET son caractère bloquant : un scan
    informatif n'arrête rien."""
    return {
        "authors": bool(config.allowed_authors),
        "provenance": config.issue_provenance_check,
        "secret_scan": config.secret_scan_enabled and config.secret_scan_blocking,
        "egress": config.egress_proxy_required and proxy_url(environ) is not None,
        "agentshield": config.ecc_enabled and config.ecc_agentshield_enabled and config.ecc_agentshield_blocking,
        "agent_permissions": permissions_enabled(environ) and not git_write_allowed(environ),
        # safe_git_settings() renvoie les réglages sûrs À APPLIQUER (core.hooksPath=/dev/null...)
        # : liste pleine = hooks neutralisés = protection active ; vide = PIPELINE_GIT_HOOKS=true.
        "git_hooks": bool(safe_git_settings(environ)),
        # Mode additions (défaut, lot 60) : la barrière reste réelle — toute
        # modification/suppression d'une ligne de test existante bloque. Seule la
        # valeur « allow » désactive la politique.
        "publish": config.publish_integrity_check
                   and config.publish_test_change_mode in ("block", "additions"),
        "proc": not config.allow_unprotected_proc,
        "agent_isolation": agent_runner.agent_url(environ) is not None,
        "dry_run": config.dry_run,
    }


def security_protections(config: Config, environ: Mapping[str, str] | None = None) -> list[tuple[str, bool, str]]:
    """Inventaire lisible des protections : (nom, active ?, variable ou état).

    Source du diagnostic de démarrage (« Protections actives ») : les détails
    citent des NOMS de variables, des états et des comptages — JAMAIS de valeur
    (une variable de réglage peut contenir un secret mal classé)."""
    state = _protection_states(config, environ)
    agentshield_state = (
        "ECC_ENABLED/ECC_AGENTSHIELD_ENABLED/ECC_AGENTSHIELD_BLOCKING"
        if not state["agentshield"] else "actif"
    )
    return [
        ("issues d'auteurs restreints", state["authors"],
         f"{len(config.allowed_authors)} compte(s)" if state["authors"] else "ALLOWED_AUTHORS"),
        ("provenance des issues (lot 17)", state["provenance"],
         "ISSUE_PROVENANCE_CHECK=true" if state["provenance"] else "ISSUE_PROVENANCE_CHECK=false"),
        ("scan de secrets avant push (gitleaks)", state["secret_scan"],
         "SECRET_SCAN_ENABLED/SECRET_SCAN_BLOCKING"),
        ("réseau sortant filtré", state["egress"],
         "EGRESS_PROXY_REQUIRED + HTTPS_PROXY présent" if config.egress_proxy_required
         else "EGRESS_PROXY_REQUIRED=false"),
        ("AgentShield bloquant avant l'IA", state["agentshield"], agentshield_state),
        ("commandes dangereuses de l'IA refusées", state["agent_permissions"],
         "AGENT_PERMISSIONS_ENABLED/AGENT_ALLOW_GIT_WRITE"),
        ("hooks git désactivés", state["git_hooks"], "PIPELINE_GIT_HOOKS"),
        ("publication contrôlée (lot 40)", state["publish"],
         "PUBLISH_INTEGRITY_CHECK/PUBLISH_TEST_CHANGE_MODE"),
        ("protection /proc sans contournement", state["proc"], "ALLOW_UNPROTECTED_PROC"),
        ("IA dans un conteneur séparé (lot 16)", state["agent_isolation"], "AGENT_RUNNER_URL"),
        ("mode test (aucune action distante mutante)", state["dry_run"], "DRY_RUN"),
    ]


def check_protection_posture(config: Config, environ: Mapping[str, str] | None = None) -> CheckResult:
    """Lot 50 : diagnostic de démarrage — quelles protections sont actives.
    Non critique dans tous les profils : c'est un état affiché, pas un jugement ;
    l'application stricte du profil est le rôle de check_profile_enforcement.
    Aucun secret n'apparaît : noms de variables et comptages seulement."""
    protections = security_protections(config, environ)
    actives = sum(1 for _, active, _ in protections if active)
    inactives = [f"{nom} ({detail})" for nom, active, detail in protections if not active]
    label = "Protections actives (lot 50)"
    detail = f"{actives}/{len(protections)} actives"
    if inactives:
        detail += " — inactives : " + ", ".join(inactives)
    return CheckResult(label, True, detail, critical=False)


def check_profile_enforcement(
    config: Config, environ: Mapping[str, str] | None = None, gitlab_authors: bool = True,
) -> list[CheckResult]:
    """Lot 50 : APPLICATION du profil — refus du démarrage quand une protection
    obligatoire est absente, invalide ou explicitement désactivée.

    - dev (défaut) : rien n'est imposé (essais, développement, rétrocompatibilité) ;
    - test : DRY_RUN=true est exigé (mode test explicite, sans publication) ;
    - production : chaque manquement est un échec CRITIQUE — le précontrôle
      refuse le run (exit 4) et --check-config échoue (exit 1), sans jamais
      remplacer une protection par un avertissement.

    Aucun accès réseau ici : cette validation est purement locale et s'exécute
    AVANT toute sonde, toute lecture GitLab et toute mutation.

    gitlab_authors=False (livraison locale --task-file, lot interne 49) : la
    restriction d'auteurs GitLab et la présence du token ne s'appliquent pas
    (tâche fournie par l'opérateur, aucun appel GitLab) ; toutes les autres
    protections restent exigées — l'IA y exécute quand même du code.

    Cas assumé non bloquant : SECURITY_PROFILE=production avec DRY_RUN=true
    (répétition recommandée avant un premier run réel — README « Dry-run »).
    """
    profile = config.security_profile
    label = f"Profil de sécurité (SECURITY_PROFILE={profile})"
    if profile == "dev":
        return [CheckResult(label, True,
                            "dev : protections affichées (lot 29), non imposées — usage d'essai",
                            critical=False)]
    if profile == "test":
        if not config.dry_run:
            return [CheckResult(label, False,
                                "DRY_RUN=false : le profil test exige DRY_RUN=true — aucune action distante "
                                "mutante n'est tolérée dans ce profil (sinon SECURITY_PROFILE=dev)",
                                critical=True)]
        return [CheckResult(label, True, "DRY_RUN=true : aucune action distante mutante", critical=False)]

    # --- production : chaque protection obligatoire manquante REFUSE ---
    state = _protection_states(config, environ)
    refus: list[CheckResult] = []

    def _refus(nom: str, detail: str) -> None:
        refus.append(CheckResult(f"Profil production : {nom}", False, detail, critical=True))

    if gitlab_authors and config.needs_gitlab and not config.gitlab_token:
        _refus("secret GitLab absent", "GITLAB_TOKEN absent : aucun accès GitLab possible (token à périmètre "
                                      "minimal recommandé — README « Sécurité »)")
    if gitlab_authors and not state["authors"]:
        _refus("auteurs d'issues non restreints",
               f"ALLOWED_AUTHORS vide : n'importe quelle issue {statuses.TODO} ferait exécuter du code par l'IA — "
               "lister les comptes GitLab de confiance")
    if gitlab_authors and not state["provenance"]:
        _refus("provenance des issues désactivée",
               f"ISSUE_PROVENANCE_CHECK=false : un membre non listé peut reposer {statuses.TODO} ou réécrire "
               "la description d'une issue autorisée")
    if not state["secret_scan"]:
        _refus("scan de secrets désactivé ou non bloquant",
               "SECRET_SCAN_ENABLED=false et/ou SECRET_SCAN_BLOCKING=false : le push n'est plus protégé par "
               "gitleaks — rétablir les deux à true")
    if not config.egress_proxy_required:
        _refus("réseau sortant non filtré",
               "EGRESS_PROXY_REQUIRED=false : l'IA a un accès Internet complet — passer la variable à true "
               "avec docker-compose.egress.yml")
    elif proxy_url(environ) is None:
        _refus("réseau filtré annoncé mais absent",
               "EGRESS_PROXY_REQUIRED=true mais aucun HTTPS_PROXY/HTTP_PROXY dans l'environnement : la "
               "restriction n'existe pas réellement (docker-compose.egress.yml)")
    if not state["agentshield"]:
        _refus("AgentShield inactif ou non bloquant",
               "ECC_ENABLED=false, ECC_AGENTSHIELD_ENABLED=false ou ECC_AGENTSHIELD_BLOCKING=false : aucune "
               "barrière déterministe avant l'IA — rétablir les trois à true")
    if not permissions_enabled(environ):
        _refus("permissions de l'agent désactivées",
               "AGENT_PERMISSIONS_ENABLED=false : aucune commande shell de l'IA n'est filtrée")
    if git_write_allowed(environ):
        _refus("écriture git rendue à l'IA",
               "AGENT_ALLOW_GIT_WRITE=true : l'IA peut commiter et pousser — repasser à false (le pipeline "
               "commite lui-même, après gitleaks)")
    if not state["git_hooks"]:
        _refus("hooks git activés",
               "PIPELINE_GIT_HOOKS=true : des hooks écrits par l'IA s'exécuteraient avec le token GitLab")
    if not config.publish_integrity_check:
        _refus("intégrité du push désactivée",
               "PUBLISH_INTEGRITY_CHECK=false : contournement explicite de la vérification d'empreinte "
               "avant commit")
    if config.publish_test_change_mode == "allow":
        _refus("tests publiables sans blocage",
               "PUBLISH_TEST_CHANGE_MODE=allow : les tests modifiés par l'IA ne bloquent plus la publication "
               "— rétablir block (strict) ou le défaut additions en production")
    if not state["proc"]:
        _refus("contournement /proc explicite",
               "ALLOW_UNPROTECTED_PROC=true : l'IA pourrait lire les secrets du pipeline via /proc — "
               "utiliser le service agent (lot 16) ou retirer ce contournement")
    if refus:
        return refus
    results = [CheckResult(label, True,
                           f"production : {sum(1 for v in state.values() if v)}/{len(state)} protections actives, "
                           "obligatoires toutes vérifiées", critical=False)]
    if config.dry_run:
        results.append(CheckResult("Profil production : répétition (DRY_RUN)", False,
                                   "DRY_RUN=true : aucune publication pour ce run — recommandé une première fois "
                                   "(README « Dry-run »), à retirer ensuite",
                                   critical=False))
    if config.publish_test_change_mode == "additions":
        # Lot 60 : avertissement simple, JAMAIS un refus — le mode défaut garde une
        # barrière réelle (modifier ou supprimer une ligne de test existante bloque).
        results.append(CheckResult(
            "Profil production : mode additions (défaut)", False,
            "PUBLISH_TEST_CHANGE_MODE=additions : les ajouts purs dans un fichier de test existant sont "
            "publiés (signalés, pas bloqués) — un ajout dans le corps d'un test peut le neutraliser "
            "(return précoce, mock). Barrière stricte : PUBLISH_TEST_CHANGE_MODE=block",
            critical=False,
        ))
    return results


def check_allowed_authors(config: Config) -> CheckResult:
    label = "Auteurs d'issues autorisés (ALLOWED_AUTHORS)"
    if not config.allowed_authors:
        return CheckResult(
            label, False,
            f"vide — n'importe quel auteur d'une issue {statuses.TODO} peut faire exécuter du code par "
            "l'IA ; liste ici les comptes GitLab de confiance",
            critical=False,
        )
    names, ids = parse_allowlist(config.allowed_authors)
    provenance = getattr(config, "issue_provenance_check", True)
    notes = []
    if not provenance:
        notes.append(f"ISSUE_PROVENANCE_CHECK=false : un membre non listé peut reposer {statuses.TODO} "
                     "ou réécrire la description d'une issue autorisée")
    if names and not ids:
        notes.append("comptes identifiés par nom seulement ; id:<n> résiste à un renommage")
    detail = ", ".join(config.allowed_authors) + (" — " + " ; ".join(notes) if notes else "")
    return CheckResult(label, provenance, detail, critical=False)


# Identifiants dans l'URL d'un remote : https://utilisateur[:secret]@hôte/...
_URL_CREDENTIALS_RE = re.compile(r"https?://[^/\s@]+@")


def check_remote_credentials(config: Config) -> CheckResult:
    """Un token écrit dans l'URL d'un remote vit en clair dans .git/config, que l'IA
    (et les tests qu'elle écrit) peut lire. Le pipeline, lui, ne l'y écrit jamais."""
    label = "Remotes git sans identifiants en clair"
    leaking = []
    for repo_name in config.repo_names():
        repo_dir = config.data_dir / repo_name
        if not repo_dir.is_dir():
            continue  # signalé par le check « Repos présents »
        result = run(["git", "remote", "-v"], cwd=repo_dir, may_fail=True)
        if result.ok and _URL_CREDENTIALS_RE.search(result.stdout):
            leaking.append(repo_name)
    if leaking:
        # On ne cite que le nom des repos : jamais l'URL, qui contient le secret.
        return CheckResult(
            label, False,
            f"identifiants dans l'URL d'un remote de : {', '.join(leaking)} — lisibles par l'IA dans "
            ".git/config. Retire-les du remote (URL HTTPS sans identifiants de ton instance) ou passe en SSH",
            critical=False,
        )
    return CheckResult(label, True, "", critical=False)


def check_repos_present(config: Config) -> CheckResult:
    missing = [name for name in config.repo_names() if not (config.data_dir / name).is_dir()]
    if missing:
        return CheckResult("Repos présents dans DATA_DIR", False, f"manquant(s) : {missing}")
    return CheckResult("Repos présents dans DATA_DIR", True, ", ".join(config.repo_names()))


def check_repo_types(config: Config) -> CheckResult:
    unknown = [f"{r.name} ({r.type})" for r in config.repos if r.type not in KNOWN_REPO_TYPES]
    if unknown:
        return CheckResult(
            "Types de repos reconnus", False,
            f"type(s) inconnu(s) — aucune commande de test définie pour : {unknown}",
        )
    return CheckResult("Types de repos reconnus", True, "")


def _sonde_ecriture(root: Path) -> None:
    """Lot 76 : sonde d'écriture privée — nom aléatoire imprévisible, création
    O_EXCL via mkstemp, écriture PAR DESCRIPTEUR (le chemin ne peut plus être
    échangé contre un lien symbolique entre-temps), suppression.

    L'ancienne sonde écrivait dans un nom FIXE (.config_check_write_test) via
    le chemin : un lien symbolique planté sur ce nom (par l'IA du repo voisin,
    un test ou un outil) faisait ÉCRASER le fichier pointé — y compris hors de
    DATA_DIR. mkstemp crée un fichier nouveau (jamais un écrasement) et l'écriture
    passe par le descripteur ouvert, pas par le chemin."""
    fd, nom = tempfile.mkstemp(prefix=".config_check_probe_", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as sonde:
            sonde.write("ok")
    finally:
        try:
            os.unlink(nom)
        except OSError:
            pass  # la sonde a déjà prouvé l'écriture ; un reste éphémère est toléré


def check_data_dir_writable(config: Config) -> CheckResult:
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
        _sonde_ecriture(config.data_dir)
        return CheckResult("DATA_DIR accessible en écriture", True, str(config.data_dir))
    except OSError as exc:
        return CheckResult("DATA_DIR accessible en écriture", False, str(exc))


_TOOLS_BY_REPO_TYPE: dict[str, tuple[str, ...]] = {
    "node": ("npm",),
    "angular": ("npm", "chromium"),  # Karma lance ChromeHeadless
    "spring": ("mvn", "java"),
    "gradle": ("gradle", "java"),
    "flutter": ("flutter", "dart"),
    "python": ("python3",),
    "php": ("php",),
    "dotnet": ("dotnet",),
    "go": ("go",),
    "rust": ("cargo", "rustc"),
    "ruby": ("ruby", "bundle"),
}
_CHROMIUM_NAMES = ("chromium-browser", "chromium", "google-chrome", "google-chrome-stable")


def _find_chromium() -> str | None:
    chrome_bin = os.environ.get("CHROME_BIN", "").strip()
    if chrome_bin:
        found = shutil.which(chrome_bin) or (chrome_bin if Path(chrome_bin).is_file() else None)
        if found:
            return found
    return next((p for p in map(shutil.which, _CHROMIUM_NAMES) if p), None)


def _agent_tools(environ: Mapping[str, str] | None = None) -> dict[str, bool] | None:
    """Outils présents dans le service agent (réponse /health), ou None hors mode agent / agent injoignable
    (le contrôle d'isolation de l'agent signale alors le problème lui-même)."""
    env = os.environ if environ is None else environ
    if not agent_runner.agent_url(env) or not env.get(agent_runner.TOKEN_ENV):
        return None
    try:
        tools = agent_runner.health(env).get("tools")
    except (OSError, ValueError):
        return None
    if not isinstance(tools, dict):
        return None
    return {str(k): v for k, v in tools.items() if isinstance(v, bool)}


def check_tools_installed(config: Config | None = None, environ: Mapping[str, str] | None = None, *,
                          agent_tools: Mapping[str, bool] | None = None) -> list[CheckResult]:
    """git et opencode toujours ; puis les outils exigés par les types de repos configurés
    (npm pour node/angular, Chromium pour Angular/Karma, mvn + java pour Spring, gradle + java pour Gradle, flutter + dart pour Flutter, python3 pour Python, et les SDK PHP/.NET/Go/Rust/Ruby adaptés).
    Sans config : ancien comportement (git, opencode, npm).

    En mode agent (AGENT_RUNNER_URL), les outils sont EXÉCUTÉS par le service agent : c'est sa présence qui compte
    (git reste local, le pipeline fait les commits). Avant, la vérification regardait le conteneur du pipeline : un outil
    présent seulement dans l'image du pipeline passait à tort, et un outil présent seulement dans l'agent (image Flutter
    Debian) était déclaré introuvable."""
    repos = list(config.repos) if config is not None else []
    tools = ["git", "opencode"] + ([] if config is not None else ["npm"])
    for repo in repos:
        tools += [t for t in _TOOLS_BY_REPO_TYPE.get(repo.type, ()) if t not in tools]
    if agent_tools is None and config is not None:
        agent_tools = _agent_tools(environ)
    results = []
    for tool in tools:
        users = [r.name for r in repos if tool in _TOOLS_BY_REPO_TYPE.get(r.type, ())]
        label = "Navigateur Chromium (CHROME_BIN)" if tool == "chromium" else f"Outil '{tool}' installé"
        if agent_tools is not None and tool != "git":
            # Ne jamais utiliser le PATH du conteneur pipeline comme repli :
            # seul le conteneur agent exécute les tests des dépôts.
            found = agent_tools.get(tool) is True
            detail = "présent dans le service agent" if found else (
                "absent ou non déclaré par le service agent" +
                (f" — requis par {', '.join(users)}" if users else ""))
            results.append(CheckResult(label, found, detail))
            continue
        path = _find_chromium() if tool == "chromium" else shutil.which(tool)
        detail = path or ("introuvable" + (" (CHROME_BIN ni chromium dans le PATH)" if tool == "chromium" else " dans le PATH")
                          + (f" — requis par {', '.join(users)}" if users else ""))
        results.append(CheckResult(label, path is not None, detail))
    return results


def check_repos_are_git(config: Config) -> list[CheckResult]:
    """Chaque repo présent dans DATA_DIR doit être la racine d'un dépôt git (pas un simple
    dossier, ni un sous-dossier d'un autre dépôt) et sa branche de base doit être accessible :
    sur GitLab si un token est configuré (git ls-remote, token hors ligne de commande),
    sinon dans les références locales."""
    results = []
    for repo in config.repos:
        remote_ns, remote_token, remote_url = config.code_remote(repo.name)
        forge = ("Gitea" if config.is_gitea(repo.name) else "Azure" if config.is_azure(repo.name)
                 else "Bitbucket" if config.is_bitbucket(repo.name) else "GitHub" if config.is_github(repo.name)
                 else "GitLab")
        env = _git_auth_env(remote_token, remote_url) if remote_token else None
        repo_dir = config.data_dir / repo.name
        if not repo_dir.is_dir():
            continue  # déjà signalé par check_repos_present
        branch = config.target_branch(repo.name)
        label = f"Dépôt git '{repo.name}' (branche {branch})"
        git = ["git", "-c", f"safe.directory={repo_dir.resolve()}"]
        top = run([*git, "rev-parse", "--show-toplevel"], cwd=repo_dir, may_fail=True)
        if not top.ok or Path(top.stdout.strip()).resolve() != repo_dir.resolve():
            why = redact_text(top.stderr.strip())[:200] if not top.ok else f"fait partie du dépôt {top.stdout.strip()}"
            results.append(CheckResult(label, False, f"pas un dépôt git à la racine de {repo_dir} ({why})"))
            continue
        if env is None:
            local = run([*git, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
                        cwd=repo_dir, may_fail=True)
            results.append(CheckResult(
                label, local.ok,
                f"vérifiée en local seulement (pas de {forge.upper()}_TOKEN)" if local.ok
                else f"origin/{branch} introuvable en local (et pas de {forge.upper()}_TOKEN pour vérifier le remote)",
            ))
            continue
        remote = run([*git, "ls-remote", "--exit-code", "--heads", _remote_url(remote_ns, repo.name, remote_url), branch],
                     cwd=repo_dir, env=env, may_fail=True, timeout=30)
        if remote.ok:
            results.append(CheckResult(label, True, f"accessible sur {forge}"))
        elif not remote.stderr.strip():
            results.append(CheckResult(label, False, f"la branche '{branch}' n'existe pas sur le remote (GIT_DEFAULT_BRANCH / GITLAB_REPOS ?)"))
        else:
            results.append(CheckResult(label, False, f"remote inaccessible : {redact_text(remote.stderr.strip())[:200]}"))
    return results


def check_timeouts(config: Config) -> CheckResult:
    problems = []
    if config.timeout_dev_sec <= 0:
        problems.append("TIMEOUT_DEV_SEC doit être > 0")
    if config.timeout_test_sec <= 0:
        problems.append("TIMEOUT_TEST_SEC doit être > 0")
    if config.test_fix_max_attempts < 0:
        problems.append("TEST_FIX_MAX_ATTEMPTS doit être >= 0")
    if config.test_fix_max_total_sec <= 0:
        problems.append("TEST_FIX_MAX_TOTAL_SEC doit être > 0")
    # Lot 43 : budgets IA — 0 = pas de plafond (durées) / désactivé (dégradation).
    if config.task_budget_total_sec < 0:
        problems.append("TASK_BUDGET_TOTAL_SEC doit être >= 0")
    if config.run_budget_total_sec < 0:
        problems.append("RUN_BUDGET_TOTAL_SEC doit être >= 0")
    if config.resume_max_attempts < 0:
        problems.append("TASK_RESUME_MAX_ATTEMPTS doit être >= 0")
    if config.provider_failures_stop < 0:
        problems.append("PROVIDER_FAILURES_STOP doit être >= 0")
    if problems:
        return CheckResult("Valeurs de timeout cohérentes", False, "; ".join(problems))
    return CheckResult("Valeurs de timeout cohérentes", True, "")


def check_models_configured(config: Config) -> CheckResult:
    missing = [
        name for name, value in (
            ("MODEL_DEV", config.model_dev),
            # MODEL_BRANCHE est ignoré par le flux principal depuis le nommage local.
            ("MODEL_FIX", config.model_fix),
        )
        if not value.strip()
    ]
    if missing:
        return CheckResult("Modèles IA configurés", False, f"vide(s) : {missing}")
    return CheckResult(
        "Modèles IA configurés", True,
        f"dev={config.model_dev}, branche={config.model_branche}, fix={config.model_fix}",
    )


def check_ecc_models(config: Config) -> CheckResult:
    """Lot 31 : rappel informatif (non critique) du modèle IA utilisé par chaque action ECC
    (revue de sécurité, relecture, message de commit, /build-fix), dédié ou de repli."""
    mapping = ", ".join(f"{action}={ecc_model_for(config, action)}" for action in ECC_MODEL_ACTIONS)
    dedicated = any(
        (config.ecc_model, config.ecc_model_security, config.ecc_model_review,
         config.ecc_model_commit_message, config.ecc_model_build_fix)
    )
    if dedicated:
        return CheckResult("Modèles IA des actions ECC", True, mapping, critical=False)
    return CheckResult(
        "Modèles IA des actions ECC", True,
        f"aucun modèle dédié (ECC_MODEL*) — repli : {mapping}",
        critical=False,
    )


def check_model_fallback(config: Config) -> CheckResult:
    """Lot 69 : rappel informatif (non critique) de la politique de fallback de modèles.

    La validation strictement bloquante vit dans Config() (chaîne vide avec
    fallback activé, catégorie inconnue, bornes négatives refusent le
    démarrage) : ici on AFFICHE la politique résolue pour que l'opérateur voie
    ce qui se passera avant le premier run."""
    if not config.model_fallback_enabled:
        return CheckResult(
            "Fallback de modèles", True,
            "désactivé (MODEL_FALLBACK_ENABLED=false) — un échec IA rejoue le même "
            "modèle (OPENCODE_MAX_TRIES), sans bascule",
            critical=False,
        )
    # Lot 70 : le remplacement du délai de l'appelant est affiché explicitement —
    # MODEL_FALLBACK_TIMEOUT_SEC écrase TIMEOUT_DEV_SEC pour TOUTES les tentatives,
    # et run_task le signale à nouveau dans les logs à chaque appel.
    timeout_txt = (
        f"{config.model_fallback_timeout_sec}s (remplace le délai de l'appel)"
        if config.model_fallback_timeout_sec else "celui de l'appelant"
    )
    return CheckResult(
        "Fallback de modèles", True,
        f"activé — principal puis secours : {' -> '.join(config.model_fallback_chain)}, "
        f"{config.model_fallback_max_attempts_per_model} essai(s)/modèle, "
        f"retries 5xx={config.model_fallback_max_retries_transient}, "
        f"timeout={timeout_txt}, "
        f"catégories={','.join(sorted(config.model_fallback_categories))}",
        critical=False,
    )


# Réglages ECC retirés : les laisser à true donnerait l'illusion d'une fonctionnalité active.
_REMOVED_ECC_SETTINGS = (
    "ECC_SECURITY_SCAN_ENABLED",    # remplacé par ECC_SECURITY_REVIEW_ENABLED (AgentShield, qui audite la config d'agent : ECC_AGENTSHIELD_ENABLED)
    "ECC_SECURITY_SCAN_BLOCKING",   # remplacé par ECC_SECURITY_REVIEW_BLOCKING
    "ECC_MEMORY_SAVE_ENABLED",      # la mémoire d'ECC fonctionne par ses hooks
)


def check_ecc_settings(config: Config) -> list[CheckResult]:
    """Avertit (non critique) si .env contient un réglage ECC supprimé encore activé, un
    profil de hooks que ECC ne reconnaît pas, ou un blocage sans la revue qui le déclenche."""
    results: list[CheckResult] = []

    stale = [
        name for name in _REMOVED_ECC_SETTINGS
        if os.environ.get(name, "").strip().lower() in ("1", "true", "yes")
    ]
    if stale:
        results.append(CheckResult(
            "Réglages ECC supprimés", False,
            f"{', '.join(stale)} activé(s) mais SANS EFFET (capacité retirée : voir README, section "
            "« Intégration ECC ») — retire-le(s) de .env",
            critical=False,
        ))

    if config.ecc_security_review_blocking and not config.ecc_security_review_enabled:
        results.append(CheckResult(
            "Revue de sécurité ECC bloquante", False,
            "ECC_SECURITY_REVIEW_BLOCKING=true sans ECC_SECURITY_REVIEW_ENABLED=true : rien ne sera bloqué",
            critical=False,
        ))
    if config.ecc_reviews_fail_closed and not config.ecc_enabled:
        results.append(CheckResult(
            "Revues ECC fail-closed", False,
            "ECC_REVIEWS_FAIL_CLOSED=true exige ECC_ENABLED=true",
        ))
    if config.design_review_required and not config.design_review_enabled:
        results.append(CheckResult(
            "Revue EGM/Goldfish obligatoire", False,
            "DESIGN_REVIEW_REQUIRED=true exige DESIGN_REVIEW_ENABLED=true",
        ))
    if config.ecc_reviews_fail_closed and not (config.ecc_security_review_enabled or config.ecc_code_review_enabled):
        results.append(CheckResult(
            "Revues ECC fail-closed", False,
            "ECC_REVIEWS_FAIL_CLOSED=true exige ECC_SECURITY_REVIEW_ENABLED=true et/ou ECC_CODE_REVIEW_ENABLED=true",
        ))

    if config.ecc_enabled and config.ecc_hook_profile.strip().lower() not in VALID_HOOK_PROFILES:
        results.append(CheckResult(
            "Profil de hooks ECC (ECC_HOOK_PROFILE)", False,
            f"{config.ecc_hook_profile!r} invalide — valeurs d'ECC : {', '.join(VALID_HOOK_PROFILES)} "
            "(le profil ne sera pas transmis)",
            critical=False,
        ))
    return results


def _opencode_config_locations(config: Config) -> tuple[list[Path], list[Path]]:
    """(fichiers de config JSON, dossiers de commandes) où opencode peut trouver ses commandes."""
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
    files = [xdg / "opencode.json", xdg / "opencode.jsonc"]
    dirs = [xdg / "command", xdg / "commands"]
    if os.environ.get("OPENCODE_CONFIG"):
        files.append(Path(os.environ["OPENCODE_CONFIG"]))
    if os.environ.get("OPENCODE_CONFIG_DIR"):
        # Dossier de config additionnel : c'est là que l'image Docker installe ECC.
        extra = Path(os.environ["OPENCODE_CONFIG_DIR"])
        files += [extra / "opencode.json", extra / "opencode.jsonc"]
        dirs += [extra / "command", extra / "commands"]
    for name in config.repo_names():
        repo = config.data_dir / name
        files += [repo / "opencode.json", repo / "opencode.jsonc",
                  repo / ".opencode" / "opencode.json", repo / ".opencode" / "opencode.jsonc"]
        dirs += [repo / ".opencode" / "command", repo / ".opencode" / "commands"]
    return files, dirs


def _command_defined(name: str, files: list[Path], dirs: list[Path]) -> bool:
    if any((d / f"{name}.md").is_file() for d in dirs):
        return True
    key = re.compile(rf'"{re.escape(name)}"\s*:')
    for path in files:
        try:
            if path.is_file() and key.search(path.read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


def check_ecc_commands(config: Config) -> list[CheckResult]:
    """Vérifie les commandes ECC réellement invoquées (plan, tdd, security, code-review,
    build-fix). L'absence est critique lorsque les revues fail-closed ou EGM obligatoire sont activés."""
    if not (config.ecc_enabled and config.ecc_invoke_commands):
        return []
    wanted = []
    if config.design_review_enabled and config.design_review_use_ecc_plan:
        wanted.append(ECC_PLAN_COMMAND)
    if config.ecc_use_tdd_workflow:
        wanted.append(ECC_TDD_COMMAND)
    if config.ecc_security_review_enabled:
        wanted.append(ECC_SECURITY_COMMAND)
    if config.ecc_code_review_enabled:
        wanted.append(ECC_REVIEW_COMMAND)
    if config.ecc_build_fix_enabled and any(r.type in BUILD_FIX_REPO_TYPES for r in config.repos):
        wanted.append(ECC_BUILD_FIX_COMMAND)
    if not wanted:
        return []
    label = "Commandes ECC disponibles pour opencode"
    files, dirs = _opencode_config_locations(config)
    missing = [name for name in wanted if not _command_defined(name, files, dirs)]
    if missing:
        return [CheckResult(
            label, False,
            f"introuvable(s) : {', '.join(missing)} (ni dans ~/.config/opencode, ni dans les repos) — "
            "installe ECC pour OpenCode (README, section « Intégration ECC ») ou mets "
            "ECC_INVOKE_COMMANDS=false",
            critical=(config.ecc_reviews_fail_closed or config.design_review_required),
        )]
    return [CheckResult(label, True, ", ".join(wanted),
                        critical=(config.ecc_reviews_fail_closed or config.design_review_required))]


def check_agentshield(config: Config) -> list[CheckResult]:
    """AgentShield activé : le binaire doit être présent. Critique seulement si le scan est
    bloquant (sinon le pipeline tourne quand même, avec une note « scan impossible »)."""
    if not (config.ecc_enabled and config.ecc_agentshield_enabled):
        return []
    label = "AgentShield installé (ECC_AGENTSHIELD_ENABLED)"
    path = shutil.which(AGENTSHIELD_BIN)
    if path is None:
        return [CheckResult(
            label, False,
            "binaire `agentshield` introuvable dans le PATH — installe le paquet npm `ecc-agentshield` "
            "(inclus dans l'image Docker) ou mets ECC_AGENTSHIELD_ENABLED=false",
            critical=config.ecc_agentshield_blocking,
        )]
    return [CheckResult(label, True, path, critical=False)]


_GATEGUARD_MARKERS = ("gateguard", "gate-guard", "gate_guard")


def _ecc_plugin_files() -> list[Path]:
    """Fichiers JS/TS des plugins opencode visibles (là où ECC dépose ses hooks)."""
    roots = []
    if os.environ.get("OPENCODE_CONFIG_DIR"):
        roots.append(Path(os.environ["OPENCODE_CONFIG_DIR"]))
    roots.append(Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode")
    if os.environ.get("NPM_TOOLS_DIR"):   # outils npm du lockfile (lot 14)
        roots.append(Path(os.environ["NPM_TOOLS_DIR"]) / "node_modules" / "ecc-universal" / ".opencode")
    if shutil.which("npm"):
        npm_root = run(["npm", "root", "-g"], cwd=Path.cwd(), timeout=15, may_fail=True)
        if npm_root.ok and npm_root.stdout.strip():
            roots.append(Path(npm_root.stdout.strip()) / "ecc-universal" / ".opencode")
    files: list[Path] = []
    for root in roots:
        for sub in (root / "plugin", root / "plugins", root / "dist" / "plugins"):
            if sub.is_dir():
                files += [p for p in sub.rglob("*") if p.suffix in (".js", ".mjs", ".ts") and p.is_file()]
    return files


def check_gateguard(config: Config, plugin_files: list[Path] | None = None) -> list[CheckResult]:
    """Informatif (non critique). GateGuard (filtre des commandes shell destructives) est un
    hook Claude Code d'ECC : le plugin OpenCode d'ECC 2.2.3 ne l'embarque pas. Sans lui,
    seuls le conteneur et ses montages limitent ce que l'agent peut détruire."""
    if not config.ecc_enabled:
        return []
    files = _ecc_plugin_files() if plugin_files is None else plugin_files
    label = "GateGuard (filtre des commandes destructives) actif pour opencode"
    if not files:
        return [CheckResult(label, False, "aucun plugin opencode trouvé (ECC installé avec --enable-hooks ?)",
                            critical=False)]
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if any(marker in text for marker in _GATEGUARD_MARKERS):
            return [CheckResult(label, True, str(path), critical=False)]
    return [CheckResult(
        label, False,
        f"absent des {len(files)} fichier(s) de plugin opencode : GateGuard est un hook Claude Code, le "
        "plugin OpenCode d'ECC ne l'embarque pas. Les commandes dangereuses sont refusées par les "
        "permissions opencode du pipeline (AGENT_PERMISSIONS_ENABLED)",
        critical=False,
    )]


def check_agent_permissions(config: Config) -> list[CheckResult]:
    """Informatif : les commandes shell dangereuses de l'agent sont-elles refusées ?
    Lot 50 : un booléen AGENT_* malformé (env_flags strict) est affiché comme
    check critique au lieu de casser --check-config avec une exception."""
    label = "Permissions opencode de l'agent (commandes dangereuses refusées)"
    try:
        rules = effective_bash_rules()
    except ValueError as exc:
        return [CheckResult(label, False, str(exc), critical=True)]
    if rules is None:
        return [CheckResult(label, False, "désactivées (AGENT_PERMISSIONS_ENABLED=false) : aucune commande "
                            "shell de l'agent n'est filtrée", critical=False)]
    needed = [c for c in ("git status", "git diff", "npm test", "mvn test")
              if decide(rules, c) == "deny"]
    if needed:
        return [CheckResult(label, False, "règles trop larges (AGENT_BASH_DENY ?) : refuseraient "
                            + ", ".join(f"`{c}`" for c in needed), critical=False)]
    denied = sum(1 for action in rules.values() if action == "deny")
    if git_write_allowed():
        return [CheckResult(label, False, f"{denied} motif(s) refusé(s), mais AGENT_ALLOW_GIT_WRITE=true : l'IA peut "
                            "lancer `git commit` et `git push` (ses commits restent annulés par le pipeline)",
                            critical=False)]
    return [CheckResult(label, True, f"{denied} motif(s) refusé(s) ; `git commit` et `git push` refusés à l'IA, "
                        "push forcé refusé", critical=False)]


def check_agent_rules(config: Config) -> list[CheckResult]:
    """Lot 20 : règles du pipeline passées à opencode (`instructions`), en plus de l'AGENTS.md du repo."""
    label = "Règles du pipeline pour l'IA (agent_rules.md)"
    path = agent_rules_path()
    if path is None:
        return [CheckResult(label, False, "désactivées (PIPELINE_AGENT_RULES=false) : l'IA ne voit que "
                            "l'AGENTS.md du repo", critical=False)]
    if not path.is_file():
        return [CheckResult(label, False, f"{path} introuvable : opencode ne chargera pas ces règles",
                            critical=False)]
    return [CheckResult(label, True, f"{path} chargé par opencode en plus de l'AGENTS.md du repo", critical=False)]


def _writable_error(directory: Path) -> str | None:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory):
            pass
    except OSError as exc:
        return str(exc)
    return None


def check_container_hardening(
    config: Config | None = None, *, status: str | None = None, mountinfo: str | None = None,
) -> list[CheckResult]:
    """Lot 14. Critique : HOME et /tmp doivent rester inscriptibles (git écrit ~/.gitconfig ;
    avec --read-only il faut les tmpfs du README). Informatif : les options de durcissement
    (--read-only, --cap-drop=ALL, no-new-privileges) qui manquent."""
    results: list[CheckResult] = []
    for label, directory, mount in (
        ("HOME accessible en écriture", Path.home(), "--tmpfs /home/node:rw,exec,uid=1000,gid=1000"),
        ("Dossier temporaire accessible en écriture", Path(tempfile.gettempdir()), "--tmpfs /tmp:rw,exec"),
    ):
        error = _writable_error(directory)
        detail = str(directory) if error is None else f"{error} — avec --read-only, ajouter {mount}"
        results.append(CheckResult(label, error is None, detail))
    known = {k: v for k, v in container_hardening(status, mountinfo).items() if v is not None}
    if known:
        missing = [HARDENING_FLAGS[k] for k, ok in known.items() if not ok]
        detail = ("options manquantes : " + ", ".join(missing) + " (README « Conteneur durci », `make check-config`)"
                  if missing else "lecture seule, aucune capacité, no-new-privileges")
        results.append(CheckResult("Conteneur durci (--read-only, --cap-drop=ALL, no-new-privileges)",
                                   not missing, detail, critical=False))
    return results


def check_secret_scan(config: Config) -> list[CheckResult]:
    """Lot 15 : gitleaks présent si la recherche de secrets est active (critique si bloquante)."""
    label = "Recherche de secrets avant le push (gitleaks)"
    if not config.secret_scan_enabled:
        return [CheckResult(label, False, "désactivée (SECRET_SCAN_ENABLED=false) : seul le nom des fichiers "
                            "est filtré avant le push", critical=False)]
    path = shutil.which(GITLEAKS_BIN)
    if path is None:
        return [CheckResult(
            label, False,
            "binaire `gitleaks` introuvable (inclus dans l'image Docker) : avec SECRET_SCAN_BLOCKING=true, "
            "aucun push ne passera",
            critical=config.secret_scan_blocking,
        )]
    # Lot 37 : mention de la liste blanche LOCALE (STATE_DIR) active sur ce déploiement.
    rules = allowlist_rules(config)
    detail = path + (f" ; liste blanche locale : {len(rules)} règle(s) tolérée(s)" if rules else "")
    return [CheckResult(label, True, detail, critical=False)]


def check_egress(
    config: Config, environ: Mapping[str, str] | None = None, *,
    direct: Callable[[str], bool] | None = None,
    via_proxy: Callable[..., bool | None] | None = None,
) -> list[CheckResult]:
    """Lot 15 : réseau sortant filtré (docker-compose.egress.yml). Critique si EGRESS_PROXY_REQUIRED."""
    required = config.egress_proxy_required
    direct = direct or direct_connection_possible
    via_proxy = via_proxy or proxy_allows
    url = proxy_url(environ)
    if not url:
        return [CheckResult("Réseau sortant filtré (proxy egress-proxy)", False,
                            "aucun HTTPS_PROXY : l'agent a un accès Internet complet (README « Réseau sortant "
                            "filtré », make run-egress)", critical=required)]
    host, port = proxy_host_port(url)
    allowed, denied = config.egress_probe_allowed or config.gitlab_host, config.egress_probe_denied
    def probe(destination: str) -> bool | None:
        # Doubles historiques à deux arguments ; les ports personnalisés ne sont
        # possibles qu'avec la sonde native (ou un double compatible).
        port = config.gitlab_port if destination == config.gitlab_host else 443
        if port == 443:
            return via_proxy(url, destination)
        return via_proxy(url, destination, port=port)
    first = probe(allowed)
    if first is None:
        return [CheckResult("Proxy sortant joignable", False, f"{host}:{port} injoignable", critical=required)]
    results = [CheckResult(f"Proxy sortant : {allowed} autorisé", bool(first),
                           f"via {host}:{port}" if first else "refusé : ajoute-le à docker/egress-proxy/allowlist.txt",
                           critical=required)]
    if allowed != config.gitlab_host:
        gitlab_allowed = probe(config.gitlab_host)
        results.append(CheckResult(
            f"Proxy sortant : GitLab {config.gitlab_host}:{config.gitlab_port} autorisé",
            bool(gitlab_allowed), "ajuster allowlist.txt et les ports Squid si nécessaire",
            critical=required,
        ))
    second = via_proxy(url, denied)
    results.append(CheckResult(f"Proxy sortant : {denied} refusé", second is False,
                               "" if second is False else "accepté : le proxy ne filtre pas", critical=required))
    leaks = direct(denied)
    results.append(CheckResult(
        "Accès direct à Internet bloqué (réseau Docker interne)", not leaks,
        "" if not leaks else f"{denied}:443 joignable sans proxy : le conteneur n'est pas sur le réseau "
        "interne (docker-compose.egress.yml)", critical=required))
    return results


def check_cgroup_filet(environ: Mapping[str, str] | None = None) -> CheckResult:
    """Lot 112 : l'état du filet cgroup au précontrôle, y compris en MODE
    MONO-CONTENEUR (le mode agent est couvert par check_agent_isolation via le
    contrat /health v3 ; jusqu'ici, le mono n'était couvert nulle part — le
    constat runner GitHub : --check-config vert, puis première commande de
    l'agent morte à 0,0 s sur « attach cgroup impossible »).

    readiness() fait le geste EXACT d'une exécution (lot 112 : un VRAI attach
    d'un enfant jetable, plus un simple mkdir qui réussissait même quand le
    noyau refusait la migration) — un attach refusé échoue ICI, avec la cause
    et la remédiation, AVANT de toucher au statut d'une issue. Critique quand
    PIPELINE_CGROUP_REQUIRED=true (défaut) et filet indisponible : le run
    réel refuserait toute commande de l'agent (lot 84). Non critique et non
    bloquant quand l'opérateur a posé PIPELINE_CGROUP_REQUIRED=false — décision
    explicite, tracée."""
    # Même dialecte que agent_server.cgroup_health : Mapping → dict (contrat
    # de cgroups.readiness/required, environ injectable pour les tests).
    environ_dict = dict(environ) if environ is not None else None
    pret, detail = cgroups.readiness(environ_dict)
    requis = cgroups.required(environ_dict)
    label = "Confinement cgroup des commandes de l'agent"
    if not requis:
        return CheckResult(label, pret, f"PIPELINE_CGROUP_REQUIRED=false : {detail}", critical=False)
    if not pret:
        return CheckResult(label, False, f"{detail} — TOUTE commande de l'agent sera refusée (lot 84)")
    return CheckResult(label, True, detail)


def check_agent_isolation(
    config: Config, environ: Mapping[str, str] | None = None, *,
    health: Callable[[], dict] | None = None,
) -> list[CheckResult]:
    """Lot 16 : opencode/npm/mvn dans le service `agent`, sans token GitLab (docker-compose.agent.yml)."""
    label = "IA dans un conteneur séparé (sans token GitLab)"
    env = os.environ if environ is None else environ
    url = agent_runner.agent_url(env)
    if not url:
        return [CheckResult(label, False, "AGENT_RUNNER_URL absent : opencode, npm et mvn tournent dans le "
                            "conteneur qui détient GITLAB_TOKEN (README « Conteneur IA séparé », make run-agent)",
                            critical=False)]
    if not env.get(agent_runner.TOKEN_ENV):
        return [CheckResult(label, False, f"{agent_runner.TOKEN_ENV} absent : le service agent refusera tout")]
    try:
        info = health() if health else agent_runner.health(env)
    except (OSError, ValueError) as exc:
        return [CheckResult(label, False, f"service agent injoignable sur {url} : {exc}")]
    secrets = info.get("secrets") or []
    if secrets:
        return [CheckResult(label, False, f"le conteneur agent détient {', '.join(secrets)} : isolation inutile")]
    # Lot 94 : l'état du confinement cgroup fait partie du contrat v3 — une
    # délégation manquante (refus fermé lot 84 : toute commande → 126) est
    # détectée ICI, au check-config, avec le geste à faire, au lieu d'un
    # échec muet à la première tâche (repro lot 94).
    cgroup = info.get("cgroup")
    if not isinstance(cgroup, dict) or type(cgroup.get("ready")) is not bool \
            or type(cgroup.get("required")) is not bool or not isinstance(cgroup.get("detail"), str):
        return [CheckResult(label, False, "contrat v3 attendu : le service ne signale pas l'état du confinement "
                            "cgroup (champ « cgroup ») — image de l'agent à mettre à jour")]
    if cgroup["required"] and not cgroup["ready"]:
        return [CheckResult(label, False,
                            f"confinement cgroup indisponible : TOUTE commande sera refusée (lot 84) — "
                            f"{cgroup['detail']}")]
    if not cgroup["required"]:
        # Décision explicite de l'opérateur (service sans filet) : non bloquant,
        # mais visible — le filet réel reste limité à killpg+subreaper.
        return [CheckResult(label, True,
                            f"{url} ; aucun secret du pipeline dans le conteneur agent ; "
                            f"PIPELINE_CGROUP_REQUIRED=false : {cgroup['detail']}", critical=False)]
    return [CheckResult(label, True,
                        f"{url} ; aucun secret du pipeline dans le conteneur agent ; "
                        f"cgroup : {cgroup['detail']}")]


def check_scanner(
    config: Config, environ: Mapping[str, str] | None = None,
    health: Callable[[], dict[str, object]] | None = None,
) -> list[CheckResult]:
    """Semgrep/Trivy : service `scanner` joignable, outils présents, aucun secret du pipeline dedans."""
    label = "Contrôles de sécurité (Semgrep/Trivy)"
    if not security_scan.enabled(config):
        return [CheckResult(label, True, "désactivés (SEMGREP_ENABLED / TRIVY_ENABLED)", critical=False)]
    problems = security_scan.validate_config(config, environ)
    if problems:
        return [CheckResult(label, False, " ; ".join(problems))]
    try:
        info = health() if health else security_scan.health(config, environ)
    except (OSError, ValueError) as exc:
        return [CheckResult(label, False, f"service scanner injoignable sur {config.scanner_runner_url} : {exc}")]
    tools = info.get("tools")
    need = [n for n, on in (("semgrep", config.semgrep_enabled), ("trivy", config.trivy_enabled)) if on]
    missing = [n for n in need if not (isinstance(tools, dict) and tools.get(n) is True)]
    if info.get("ok") is not True or missing:
        return [CheckResult(label, False, "service scanner invalide : outil(s) absent(s) "
                            f"({', '.join(missing) or 'réponse inattendue'}) — image à reconstruire")]
    if info.get("commands") != sorted(security_scan_commands()):
        return [CheckResult(label, False, "ce service n'est pas un scanner (AGENT_ROLE=scanner attendu) : "
                            f"commandes {info.get('commands')}")]
    secrets = info.get("secrets")
    if isinstance(secrets, list) and secrets:
        return [CheckResult(label, False, f"le conteneur scanner détient {', '.join(map(str, secrets))}")]
    return [CheckResult(label, True, f"{config.scanner_runner_url} ; outils : {', '.join(need)} ; "
                        f"périmètre : {config.security_scan_scope}")]


def security_scan_commands() -> list[str]:
    from .agent_server import SCANNER_COMMANDS
    return sorted(SCANNER_COMMANDS)


def check_state_dir(config: Config, environ: Mapping[str, str] | None = None) -> CheckResult:
    """Lot 1 : verrou/heartbeat/historique hors du volume que le conteneur agent peut écrire."""
    label = "Fichiers d'état du pipeline (STATE_DIR)"
    env = os.environ if environ is None else environ
    root = config.state_root
    try:
        data, state = config.data_dir.resolve(), root.resolve()
    except OSError as exc:
        return CheckResult(label, False, f"chemin illisible : {exc}")
    if agent_runner.agent_url(env) and (state == data or data in state.parents):
        return CheckResult(label, False, f"{root} est dans DATA_DIR, monté en écriture par le conteneur agent : "
                           "il pourrait falsifier verrou, heartbeat et historique. Posez STATE_DIR=/state "
                           "(docker-compose.agent.yml le fait)", critical=False)
    if config.state_dir is None:
        return CheckResult(label, True, f"STATE_DIR non défini : {root} (DATA_DIR)")
    try:
        root.mkdir(parents=True, exist_ok=True)
        # Lot 76 : même sonde que check_data_dir_writable (nom aléatoire O_EXCL,
        # écriture par descripteur) — le nom fixe suivait les liens symboliques.
        _sonde_ecriture(root)
    except OSError as exc:
        return CheckResult(label, False, f"{root} non inscriptible : {exc}")
    return CheckResult(label, True, str(root))


def check_git_config_safe(config: Config) -> list[CheckResult]:
    """Lot 16 : hooks git neutralisés, et pas de clé à risque dans le .git/config des repos."""
    results = []
    if not safe_git_settings():
        results.append(CheckResult("Hooks git du repo", False, "PIPELINE_GIT_HOOKS=true : les hooks écrits "
                                   "par l'agent s'exécuteraient avec le token GitLab", critical=False))
    for repo in config.repos:
        repo_dir = config.data_dir / repo.name
        if not (repo_dir / ".git").exists():
            continue
        keys = unsafe_git_config_keys(repo_dir)
        results.append(CheckResult(
            f"Config git de '{repo.name}' (clés à risque)", not keys,
            f"clés refusées : {', '.join(keys)} — retirez-les ou listez-les dans PIPELINE_GIT_ALLOWED_KEYS"
            if keys else "aucune clé à risque"))
    return results


def check_task_e2e(config: Config) -> list[CheckResult]:
    if not config.task_e2e_enabled:
        return [CheckResult("E2E de tâche", True, "désactivé (TASK_E2E_ENABLED=false)")]
    try:
        validate_settings(config)
    except ValueError as exc:
        return [CheckResult("E2E de tâche", False, str(exc))]
    repos = [repo for repo in config.repos if repo.type == "angular"]
    if not repos:
        return [CheckResult("E2E de tâche", False, "aucun repo Angular configuré")]
    checks: list[CheckResult] = []
    if config.task_e2e_screenshots_enabled:
        checks.append(CheckResult(
            "Captures E2E GitLab", True,
            "opt-in actif : données de test uniquement ; maximum 3 PNG/issue, 2 MiB/PNG ; "
            "captures réellement disponibles à vérifier avec Playwright ; aucune publication dans ce contrôle",
            critical=False,
        ))
    for repo in repos:
        try:
            runner_path(config.data_dir / repo.name)
        except (OSError, ValueError) as exc:
            checks.append(CheckResult(f"E2E {repo.name}", False, str(exc)))
        else:
            checks.append(CheckResult(f"E2E {repo.name}", True,
                                      "CLI local présent ; navigateur/application et configuration à valider "
                                      "par une exécution réelle (aucun navigateur lancé ici)"))
    return checks


def check_show_commands(config: Config) -> CheckResult:
    """Lot 30 : visibilité opt-in des commandes exécutées (débogage, sans secret)."""
    if commandes_affichees():
        return CheckResult(
            "Affichage des commandes", True,
            "SHOW_COMMANDS actif : chaque commande exécutée (IA, tests, E2E, git) est affichée en INFO, "
            "redigée sans secret. À désactiver en exploitation normale.",
            critical=False,
        )
    return CheckResult(
        "Affichage des commandes", True,
        "SHOW_COMMANDS absent : commandes non affichées (activer SHOW_COMMANDS=true pour déboguer)",
        critical=False,
    )


def check_reasoning_effort() -> CheckResult:
    """Lot 36 : effort de raisonnement transmis à chaque appel IA (informatif).

    Valeur provider-specific transmise telle quelle (minimal/low/medium/high/max/xhigh) ;
    vide : aucun drapeau (effort par défaut du fournisseur). Le drapeau réel
    (--variant par défaut) n'est pas vérifié contre le binaire : c'est un affichage."""
    value = os.environ.get("OPENCODE_REASONING_EFFORT", DEFAULT_EFFORT_VALUE).strip()
    if not value:
        return CheckResult(
            "Effort de raisonnement", True,
            "OPENCODE_REASONING_EFFORT vide : aucun drapeau d'effort transmis (effort par défaut du fournisseur)",
            critical=False,
        )
    flag = os.environ.get("OPENCODE_EFFORT_FLAG", DEFAULT_EFFORT_FLAG).strip()
    detail = f"chaque appel IA reçoit {flag} {value}"
    if flag != DEFAULT_EFFORT_FLAG:
        detail += f" (OPENCODE_EFFORT_FLAG personnalisé ; défaut {DEFAULT_EFFORT_FLAG})"
    if not (flag.startswith("--") and len(flag) > 2 and "=" not in flag and " " not in flag):
        detail += f" — OPENCODE_EFFORT_FLAG={flag!r} ignoré (drapeau attendu), repli sur {DEFAULT_EFFORT_FLAG}"
    detail += " — valeur provider-specific (ex. minimal/low/medium/high/max/xhigh)"
    return CheckResult("Effort de raisonnement", True, detail, critical=False)


# --- Lot 37 (optionnel) : intégrité du dossier ECC ------------------------------------------
# ECC_INTEGRITY_CHECK=1/true/yes/on (lecteur strict env_flags, lot 67) : empreinte SHA-256
# de tous les fichiers de OPENCODE_CONFIG_DIR
# (prompts, commandes, plugins — tout ce que le pipeline exécute en tant qu'agent) comparée
# à la baseline STATE_DIR/.pipeline-ecc-baseline.json à chaque --check-config. Une
# modification silencieuse d'ECC (compromission, mise à jour non maîtrisée) est signalée.

def check_ecc_integrity(config: Config) -> CheckResult:
    """Lot 37 (optionnel, ECC_INTEGRITY_CHECK=true) : intégrité du dossier ECC.

    Premier appel : baseline initiale écrite (le check passe). Appels suivants : toute
    différence (fichier modifié, ajouté, supprimé) est un avertissement non critique —
    à vérifier, puis supprimer la baseline pour réinitialiser après une mise à jour
    légitime d'ECC."""
    label = "Intégrité du dossier ECC"
    # Lot 67 : lecture stricte env_flags (dialecte 1/true/yes/on) — « on » active
    # réellement le contrôle et une valeur malformée a déjà été refusée par
    # Config() (liste __post_init__) ; le même parseur reste un second rempart.
    if not env_flags.env_bool("ECC_INTEGRITY_CHECK", False):
        return CheckResult(label, True, "désactivée (ECC_INTEGRITY_CHECK=1/true/yes/on pour l'activer)", critical=False)
    raw = os.environ.get("OPENCODE_CONFIG_DIR", "").strip()
    if not raw:
        return CheckResult(label, False, "activée sans OPENCODE_CONFIG_DIR : rien à vérifier", critical=False)
    root = Path(raw)
    if not root.is_dir():
        return CheckResult(label, False, f"dossier ECC absent : {root}", critical=False)
    current = _ecc_tree_hashes(root)
    if not current:
        return CheckResult(label, False, f"aucun fichier à empreinter dans {root}", critical=False)
    baseline_path = config.state_root / _ECC_INTEGRITY_BASELINE
    try:
        previous = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = None
    if not isinstance(previous, dict):
        try:
            config.state_root.mkdir(parents=True, exist_ok=True)
            write_state_file(baseline_path, json.dumps(current, sort_keys=True, indent=1))
        except OSError as exc:
            return CheckResult(label, False, f"baseline non écrite : {exc}", critical=False)
        return CheckResult(label, True,
                           f"baseline initiale créée ({len(current)} fichier(s)) — {baseline_path}", critical=False)
    changed = sorted(k for k, v in current.items() if k in previous and previous[k] != v)
    added = sorted(k for k in current if k not in previous)
    removed = sorted(k for k in previous if k not in current)
    if not (changed or added or removed):
        return CheckResult(label, True, f"{len(current)} fichier(s) inchangé(s)", critical=False)

    def _shorten(items: list[str]) -> str:
        return ", ".join(items[:5]) + (f" (+{len(items) - 5})" if len(items) > 5 else "")

    return CheckResult(
        label, False,
        f"ECC modifié depuis la baseline — modifiés : {_shorten(changed) or 'aucun'} ; "
        f"ajoutés : {_shorten(added) or 'aucun'} ; supprimés : {_shorten(removed) or 'aucun'}. "
        f"Vérifie (mise à jour légitime ? compromission ?), puis supprime {baseline_path.name} "
        "pour réinitialiser",
        critical=False,
    )


# --- Lot 40 : politique de publication -------------------------------------------------------
def check_publication_policy(config: Config) -> CheckResult:
    """Lot 40/60 : barrière de publication avant push (informatif, échec fermé côté
    pipeline). Une valeur de mode inconnue est signalée : le pipeline la traite
    comme « block », mais l'opérateur doit savoir que sa valeur n'est pas lue."""
    mode = config.publish_test_change_mode
    if mode == "allow":
        detail = ("PUBLISH_TEST_CHANGE_MODE=allow : les modifications de tests/validation sont "
                  "signalées mais NE bloquent PAS le push (comportement historique, choix explicite)")
    elif mode == "additions":
        detail = ("PUBLISH_TEST_CHANGE_MODE=additions (défaut) : dans un fichier de test existant, les "
                  "ajouts purs (aucune ligne existante retirée ni modifiée) sont signalés sans blocage ; "
                  "modifier ou supprimer une ligne existante bloque (risque résiduel : un ajout dans le "
                  "corps d'un test peut le neutraliser — return précoce, mock)")
    elif mode == "block":
        detail = ("PUBLISH_TEST_CHANGE_MODE=block : toucher un test existant, une config de "
                  "test, un script de validation ou un workflow CI bloque le push (mode strict)")
    else:
        return CheckResult(
            "Politique de publication", False,
            f"PUBLISH_TEST_CHANGE_MODE={mode!r} inconnu (attendu block|additions|allow) — le pipeline applique "
            "« block » (échec fermé) : corrige la valeur",
            critical=False,
        )
    if config.publish_test_change_allowed_paths:
        globs = ", ".join(config.publish_test_change_allowed_paths[:5])
        extra = f" (+{len(config.publish_test_change_allowed_paths) - 5})" if len(config.publish_test_change_allowed_paths) > 5 else ""
        detail += f" ; exceptions : {globs}{extra}"
    if not config.publish_integrity_check:
        detail += " ; ⚠️ PUBLISH_INTEGRITY_CHECK=false : l'empreinte du contenu validé est DÉSACTIVÉE (contournement explicite)"
    return CheckResult("Politique de publication", True, detail, critical=False)


def run_all_checks(config: Config) -> list[CheckResult]:
    """Exécute tous les checks. Ordre pensé pour que les checks rapides et
    locaux passent avant les appels réseau (échec rapide si la config de base
    est déjà cassée)."""
    results: list[CheckResult] = []

    results.append(check_models_configured(config))
    results.append(check_timeouts(config))
    results.append(check_show_commands(config))   # lot 30
    results.append(check_reasoning_effort())      # lot 36
    results.append(check_publication_policy(config))   # lot 40
    results.extend(check_task_e2e(config))
    results.append(check_repo_types(config))
    results.append(check_data_dir_writable(config))
    results.append(check_state_dir(config))
    results.extend(check_container_hardening(config))
    results.append(check_repos_present(config))
    results.extend(check_repos_are_git(config))
    results.extend(check_tools_installed(config))

    token_check = check_gitlab_token(config)
    results.append(token_check)
    results.append(check_gitlab_project(config, token_ok=token_check.ok))
    results.extend(check_github(config))
    results.extend(check_bitbucket(config))
    results.extend(check_gitea(config))
    results.extend(check_azure(config))
    results.extend(check_jira(config))
    results.extend(check_github_issues(config))
    results.extend(check_external_tracker(config))

    results.append(check_telegram_bot(config))
    results.append(check_telegram_chat_id(config))
    results.append(check_notification_channels(config))
    results.append(check_allowed_authors(config))
    results.append(check_env_secrets(config))     # lot 29 (R4)
    results.append(check_env_allowlist(config))   # lot 73 : visibilité de la liste blanche
    results.append(check_security_profile(config))  # lot 29 (R5)
    results.append(check_protection_posture(config))  # lot 50 : diagnostic
    results.extend(check_profile_enforcement(config))  # lot 50 : application du profil
    results.append(check_remote_credentials(config))
    results.extend(check_ecc_settings(config))
    results.append(check_ecc_models(config))   # lot 31
    results.append(check_model_fallback(config))   # lot 69
    results.extend(check_ecc_commands(config))
    results.append(check_ecc_integrity(config))   # lot 37 (optionnel)
    results.extend(check_agentshield(config))
    results.extend(check_gateguard(config))
    results.extend(check_agent_permissions(config))
    results.extend(check_agent_rules(config))
    results.extend(check_secret_scan(config))
    results.extend(check_egress(config))
    # Lot 112 : VRAI attach, mono-conteneur. Lot 123 : en MODE AGENT, le confinement vit dans le conteneur `agent`
    # (délégation cgroup du service agent) — le conteneur `pipeline`, volontairement SANS montage cgroup (volumes
    # !override), n'a aucun sous-groupe à créer : l'y vérifier échouait à tort (« Errno 30, système de fichiers en
    # lecture seule ») et bloquait un run pourtant sain. L'état réel du filet y est contrôlé par
    # check_agent_isolation via /health (contrat v3) — même exigence, au bon endroit.
    if not agent_runner.agent_url():
        results.append(check_cgroup_filet())
    results.extend(check_agent_isolation(config))
    results.extend(check_scanner(config))
    results.extend(check_git_config_safe(config))

    return results
