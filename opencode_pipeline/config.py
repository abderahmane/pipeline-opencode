"""
Configuration centralisée du pipeline — équivalent du node "Config" du workflow n8n.

Toutes les valeurs peuvent être surchargées par variables d'environnement
(pratique pour dev vs prod, ou pour ne jamais committer un token).
"""
from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from opencode_pipeline.operational_limits import setting

from . import env_flags, hardening
from .gitlab_url import DEFAULT_GITLAB_URL, api_url, normalize_gitlab_url
from .run_logs import DEFAULT_LOG_BASE_URL, normalize_log_base_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RepoConfig:
    name: str
    type: str  # node/angular/spring/gradle/flutter/python/php/dotnet/go/rust/ruby/docs ; les alias sont normalisés
    branch: str | None = None  # branche cible ; None -> Config.default_branch


# Frameworks JavaScript qui se testent comme « node » (npm ci puis npm test) : REPOS="app:react" équivaut à
# "app:node". Le nom exact (minuscules) est requis, comme pour les autres types.
REPO_TYPE_ALIASES: dict[str, str] = {
    "react": "node", "vue": "node", "svelte": "node", "next": "node", "nextjs": "node", "nuxt": "node",
    "vite": "node", "nest": "node", "nestjs": "node", "express": "node",
    # Projets Python testés avec pytest.
    "django": "python", "flask": "python", "fastapi": "python",
    # Projets Java/Kotlin construits avec Gradle (`gradle test`) ; Maven reste « spring ».
    "kotlin": "gradle", "ktor": "gradle",
    # PHP : Laravel et Symfony utilisent le même runtime, avec détection du lanceur.
    "laravel": "php", "symfony": "php",
    # .NET : le SDK et dotnet test sont communs aux variantes ASP.NET.
    "aspnet": "dotnet", "aspnetcore": "dotnet", "asp-net-core": "dotnet",
    # Go : le framework HTTP n'affecte pas la commande `go test`.
    "gin": "go", "fiber": "go", "echo": "go",
    # Rust : Cargo couvre les deux serveurs HTTP.
    "axum": "rust", "actix": "rust", "actix-web": "rust",
    "rails": "ruby", "ruby-on-rails": "ruby",
}


def _parse_repos(raw: str | None) -> list[RepoConfig]:
    """REPOS="todo-backend:node,todo-frontend:angular:develop" (ancien nom : GITLAB_REPOS) -> repos gérés.

    Format : nom:type[:branche_cible], séparés par des virgules. La branche cible est
    optionnelle (sinon GIT_DEFAULT_BRANCH). Absent ou vide -> repos par défaut."""
    if raw is None or not raw.strip():
        return [
            RepoConfig("todo-backend", "node"),
            RepoConfig("todo-frontend", "angular"),
        ]
    repos: list[RepoConfig] = []
    for item in raw.split(","):
        if not item.strip():
            continue
        parts = [p.strip() for p in item.split(":")]
        if len(parts) not in (2, 3) or not all(parts):
            raise ValueError(f"REPOS/GITLAB_REPOS : entrée invalide {item.strip()!r} (attendu nom:type ou nom:type:branche)")
        repos.append(RepoConfig(parts[0], REPO_TYPE_ALIASES.get(parts[1], parts[1]), parts[2] if len(parts) == 3 else None))
    names = [r.name for r in repos]
    if not repos or len(set(names)) != len(names):
        raise ValueError(f"REPOS/GITLAB_REPOS : liste vide ou repo en double ({raw!r})")
    return repos


def repos_setting() -> str | None:
    """Valeur de REPOS (nom neutre), sinon de GITLAB_REPOS (ancien nom, conservé comme alias).

    REPOS l'emporte quand les deux sont définies ; une divergence est signalée (jamais fusionnée)."""
    new, old = os.environ.get("REPOS"), os.environ.get("GITLAB_REPOS")
    new_set, old_set = bool(new and new.strip()), bool(old and old.strip())
    if new_set and old_set and (new or "").strip() != (old or "").strip():
        logger.warning("REPOS et GITLAB_REPOS sont tous deux définies et différentes : REPOS est utilisée "
                       "(GITLAB_REPOS est l'ancien nom, à supprimer).")
    if new_set:
        return new
    return old if old_set else None


def _default_repos() -> list[RepoConfig]:
    return _parse_repos(repos_setting())


def _parse_csv(raw: str | None) -> list[str]:
    """"alice, Bob ,," -> ["alice", "bob"] (minuscules : les noms d'utilisateur GitLab
    ne sont pas sensibles à la casse)."""
    return [part.strip().lower() for part in (raw or "").split(",") if part.strip()]


def _parse_paths(raw: str | None) -> list[str]:
    """Liste de chemins/globs séparés par des virgules, SENSIBLES À LA CASSE (ce sont
    des chemins de fichiers, pas des comptes GitLab). Dédupliquée, ordre conservé."""
    out: list[str] = []
    for part in (raw or "").split(","):
        value = part.strip()
        if value and value not in out:
            out.append(value)
    return out


def _parse_optional_positive_int(raw: str | None, default: int | None) -> int | None:
    """Parse une variable d'env en int, avec la convention : absent -> default,
    "0" ou vide -> None (= pas de limite), sinon la valeur entière."""
    if raw is None or raw.strip() == "":
        return default
    value = int(raw)
    return None if value <= 0 else value


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise ValueError("un entier strictement positif est requis")
    return value


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    """Lot 76 : lecture stricte d'un nombre décimal d'environnement.

    Absent ou vide : défaut du projet. Toute autre valeur doit être un décimal
    FINI >= minimum — sinon ValueError citant la VARIABLE (jamais la valeur) :
    le démarrage est refusé avec un message clair, partout (main, watchdog,
    debug_task). Avant : un float() brut plantait « could not convert string
    to float » sans nom de variable, et acceptait « -1 » et « nan » jusqu'à
    faire lever time.sleep en plein run (ValueError profonde, sans contexte)."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(
            f"{name} : nombre décimal attendu (défaut {default}) — démarrage refusé"
        ) from None
    if not math.isfinite(value) or value < minimum:
        raise ValueError(
            f"{name} : doit être un nombre décimal fini >= {minimum} — démarrage refusé"
        )
    return value


@dataclass
class Config:
    # --- Repos gérés par le pipeline ---
    repos: list[RepoConfig] = field(default_factory=_default_repos)

    # --- Modèles IA ---
    model_branche: str = field(
        default_factory=lambda: os.environ.get("MODEL_BRANCHE", "glm-flash/glm-5.3-flash")
    )
    model_dev: str = field(
        default_factory=lambda: os.environ.get("MODEL_DEV", "glm-flash/glm-5.3-flash")
    )
    # Modèle utilisé pour la boucle d'auto-correction des tests. Par défaut la
    # valeur EFFECTIVE de MODEL_DEV (héritage implémenté au lot 82 — audit
    # CFG-05 : la doc le promettait, le code posait un littéral identique au
    # seul défaut) ; en cas d'enlisement, poser ici un modèle DIFFÉRENT (un
    # second regard a plus de chances de sortir d'une erreur sur laquelle le
    # premier modèle tourne en boucle). Vide ou absent = hériter de MODEL_DEV.
    model_fix: str = field(
        default_factory=lambda: os.environ.get("MODEL_FIX")
        or os.environ.get("MODEL_DEV")
        or "glm-flash/glm-5.3-flash"
    )

    # --- Retry léger sur les appels OpenCode eux-mêmes (erreurs transitoires) ---
    # Distinct de la boucle d'auto-correction (test_fix_*) : ici on rejoue LE
    # MÊME appel (même prompt, même modèle) tel quel, sans rien changer au
    # code — pour absorber une erreur serveur passagère (ex: "UnknownError"/
    # "Unexpected server error" du provider IA), pas pour corriger un bug réel.
    # opencode_max_tries=1 désactive ce retry (comportement d'avant).
    opencode_max_tries: int = field(
        default_factory=lambda: int(os.environ.get("OPENCODE_MAX_TRIES", "2"))
    )
    opencode_retry_wait_sec: float = field(
        # Lot 76 : lecture stricte (_env_float) — -1, nan ou une valeur non
        # numérique refusent le démarrage avec un message clair, au lieu d'être
        # acceptés puis de faire lever time.sleep en plein run.
        default_factory=lambda: _env_float("OPENCODE_RETRY_WAIT_SEC", 5.0)
    )

    # --- Fallback automatique de modèles (lot 69, désactivé par défaut) ---
    # Quand une requête OpenCode échoue pour une raison récupérable (crédits
    # épuisés, limite de débit, erreur serveur, timeout, modèle indisponible),
    # le pipeline peut rejouer la requête sur le modèle de secours suivant.
    # Mécanisme indépendant de tout plugin externe ; sans activation, le
    # comportement est strictement inchangé. Voir opencode_pipeline/
    # model_fallback.py (classification + politique) et le README « Fallback
    # automatique de modèles » (table des catégories et limites de détection).
    model_fallback_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("MODEL_FALLBACK_ENABLED", False)
    )
    # Liste ordonnée des modèles de secours (le modèle principal reste celui de
    # l'appel : MODEL_DEV pour la tâche, MODEL_FIX pour la correction, etc.).
    # Séparés par des virgules ; doublons retirés en conservant l'ordre.
    model_fallback_chain: list[str] = field(
        default_factory=lambda: [
            p.strip() for p in os.environ.get("MODEL_FALLBACK_CHAIN", "").split(",")
            if p.strip()
        ]
    )
    # Budget de tentatives par modèle pour les catégories rejouables
    # (rate_limit, timeout, erreur inconnue) ; les catégories à bascule
    # immédiate (credits, auth, model_unavailable, upstream_auth) n'en font
    # qu'une quelle que soit cette valeur.
    model_fallback_max_attempts_per_model: int = field(
        default_factory=lambda: _positive_int(
            os.environ.get("MODEL_FALLBACK_MAX_ATTEMPTS_PER_MODEL", "2"))
    )
    # Essais supplémentaires pour les erreurs serveur temporaires (5xx) avant
    # de passer au modèle suivant : budget effectif = min(attempts, 1 + retries).
    model_fallback_max_retries_transient: int = field(
        default_factory=lambda: int(
            os.environ.get("MODEL_FALLBACK_MAX_RETRIES_TRANSIENT", "1"))
    )
    # Backoff exponentiel (base doublée à chaque essai, plafonné) pour les
    # erreurs serveur temporaires et les erreurs inconnues.
    model_fallback_backoff_base_sec: float = field(
        default_factory=lambda: _env_float(
            "MODEL_FALLBACK_BACKOFF_BASE_SEC", 5.0)
    )
    model_fallback_backoff_max_sec: float = field(
        default_factory=lambda: _env_float(
            "MODEL_FALLBACK_BACKOFF_MAX_SEC", 60.0))
    # Attente de base (progressive, doublée) avant de rejouer un 429 sur le
    # même modèle.
    model_fallback_rate_limit_wait_sec: float = field(
        default_factory=lambda: _env_float(
            "MODEL_FALLBACK_RATE_LIMIT_WAIT_SEC", 30.0))
    # Catégories d'erreurs autorisant le passage au modèle suivant (noms
    # séparés par des virgules). Défaut : toutes sauf « unknown » (une erreur
    # sans motif connu n'est JAMAIS supposée récupérable). Vide = défaut.
    model_fallback_categories: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            p.strip() for p in os.environ.get("MODEL_FALLBACK_CATEGORIES", "").split(",")
            if p.strip()
        )
    )
    # Timeout par tentative de fallback ; vide/0 : le timeout de l'appelant
    # s'applique (TIMEOUT_DEV_SEC, ecc_secondary_timeout_sec...).
    model_fallback_timeout_sec: int | None = field(
        default_factory=lambda: _parse_optional_positive_int(
            os.environ.get("MODEL_FALLBACK_TIMEOUT_SEC"), None)
    )

    # --- Boucle d'auto-correction des tests ---
    # Si les tests échouent, renvoie l'erreur à l'IA (avec model_fix) pour
    # qu'elle corrige, puis retente les tests — jusqu'à ce nombre de fois avant
    # d'abandonner définitivement. 0 désactive l'auto-correction.
    test_fix_max_attempts: int = field(
        default_factory=lambda: int(os.environ.get("TEST_FIX_MAX_ATTEMPTS", "3"))
    )
    # Budget de temps CUMULÉ (secondes) pour toute la boucle de correction d'un
    # repo, tous essais confondus. Distinct de timeout_dev_sec (qui limite une
    # seule tentative) : sans ce garde-fou, 3 tentatives à ~30 min chacune
    # (timeout_dev_sec) pourraient à elles seules occuper le pipeline pendant
    # ~1h30 sur un seul repo pathologique. Dès que ce budget est dépassé, la
    # boucle s'arrête même s'il reste des tentatives disponibles.
    test_fix_max_total_sec: int = field(
        default_factory=lambda: int(os.environ.get("TEST_FIX_MAX_TOTAL_SEC", "3600"))
    )

    # --- Lot 43 : budgets IA (durées, reprises, dégradation contrôlée) ---
    # Plafond de durée TOTALE d'une tâche (développement IA + reprises techniques
    # + corrections le cas échéant), en secondes. Contrôlé avant CHAQUE appel IA :
    # épuisé, la tâche échoue avec une note explicite au lieu de consommer encore.
    # 0 = pas de plafond supplémentaire (comportement historique : seuls les
    # plafonds par étape TIMEOUT_DEV_SEC / TEST_FIX_MAX_TOTAL_SEC s'appliquent).
    task_budget_total_sec: int = field(
        default_factory=lambda: int(os.environ.get("TASK_BUDGET_TOTAL_SEC", "0"))
    )
    # Plafond de durée TOTALE du run entier, en secondes. Au-delà, plus AUCUNE
    # nouvelle tâche ni nouveau repo n'est démarré : arrêt propre, tâches
    # restantes laissées en status::todo, récapitulatif et historique écrits.
    # 0 = pas de plafond (comportement historique).
    run_budget_total_sec: int = field(
        default_factory=lambda: int(os.environ.get("RUN_BUDGET_TOTAL_SEC", "0"))
    )
    # Nombre maximal de tentatives (runs) par issue en mode reprise
    # (--issue N --resume), toutes tentatives antérieures confondues (lues dans
    # l'historique). Au-delà, la reprise est refusée avec une note explicite :
    # un humain arbitre (TASK_RESUME_MAX_ATTEMPTS=0 interdit toute reprise).
    resume_max_attempts: int = field(
        default_factory=lambda: int(os.environ.get("TASK_RESUME_MAX_ATTEMPTS", "3"))
    )
    # Dégradation contrôlée : après N tâches CONSÉCUTIVES échouées sur une
    # indisponibilité du fournisseur IA (timeout local, 429, 5xx, authentification
    # amont), le run s'arrête proprement — les tâches restantes ne sont PAS
    # démarrées (laissées status::todo) au lieu d'être échouées une à une contre
    # un fournisseur mort. Aucun changement de modèle automatique ICI : seule la
    # chaîne de fallback OPTIONNELLE (MODEL_FALLBACK_ENABLED, false par défaut —
    # lot 69) peut rejouer une requête sur un autre modèle.
    # 0 = désactivé (comportement historique : chaque tâche échoue individuellement).
    provider_failures_stop: int = field(
        default_factory=lambda: int(os.environ.get("PROVIDER_FAILURES_STOP", "3"))
    )

    # Lot 121 : périmètre de repos d'un run. Faux (défaut) : une issue dont un label repo:: est absent de
    # GITLAB_REPOS passe en status::error (comportement historique, filet contre une faute de frappe). Vrai :
    # elle reste status::todo, ignorée par CE run — pour deux runs aux GITLAB_REPOS différents (ex. repos Alpine
    # et repos Flutter, images distinctes) qui se partagent le même projet d'issues.
    repo_scope_skip: bool = field(
        default_factory=lambda: env_flags.env_bool("REPO_SCOPE_SKIP", False)
    )

    # V2-L13 : récupération/notifications strictement bornées à un dépôt.
    scoped_issue_recovery: bool = field(
        default_factory=lambda: env_flags.env_bool("SCOPED_ISSUE_RECOVERY", False)
    )

    # Lot 122 : garde-fous du mode autonome (cron + merge automatique). Faux par défaut : comportement inchangé.
    # stop_if_open_mr : ne démarre aucune issue tant qu'une MR ouverte du pipeline attend un merge sur un repo du lot.
    # stop_if_error : ne démarre aucune issue tant qu'une issue status::error du même repo attend l'opérateur.
    stop_if_open_mr: bool = field(
        default_factory=lambda: env_flags.env_bool("STOP_IF_OPEN_MR", False)
    )
    stop_if_error: bool = field(
        default_factory=lambda: env_flags.env_bool("STOP_IF_ERROR", False)
    )

    # Lot 27 : E2E ciblé sur les tâches Angular, indépendant d'ECC/MCP.
    task_e2e_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("TASK_E2E_ENABLED", False)
    )
    task_e2e_base_url: str = field(
        default_factory=lambda: os.environ.get("TASK_E2E_BASE_URL", "").strip()
    )
    task_e2e_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("TASK_E2E_TIMEOUT_SEC", "900"))
    )

    # Capture = publication de pixels potentiellement sensibles : opt-in.
    task_e2e_screenshots_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("TASK_E2E_SCREENSHOTS_ENABLED", False)
    )

    # --- Timeouts (secondes) ---
    timeout_dev_sec: int = field(default_factory=lambda: int(os.environ.get("TIMEOUT_DEV_SEC", "1800")))
    timeout_test_sec: int = field(default_factory=lambda: int(os.environ.get("TIMEOUT_TEST_SEC", "900")))

    # Lot 2 : borne de CHAQUE commande Git ; un push peut faire trois essais.
    git_timeout_sec: int = field(default_factory=lambda: _positive_int(os.environ.get("GIT_TIMEOUT_SEC", "300")))

    # --- GitLab ---
    gitlab_url: str = field(default_factory=lambda: os.environ.get("GITLAB_URL", DEFAULT_GITLAB_URL))
    namespace: str = field(default_factory=lambda: os.environ.get("GITLAB_NAMESPACE", "abdasidi"))
    tasks_project: str = field(
        default_factory=lambda: os.environ.get("GITLAB_TASKS_PROJECT", "abdasidi/taches-demo")
    )
    # Comptes GitLab (séparés par des virgules) dont les issues peuvent déclencher
    # l'IA. Le texte d'une issue devient le prompt d'un agent qui exécute des
    # commandes : quiconque peut créer une issue status::todo peut donc, sans
    # filtre, faire exécuter du code. Vide = pas de filtre (rétrocompatible).
    allowed_authors: list[str] = field(default_factory=lambda: _parse_csv(os.environ.get("ALLOWED_AUTHORS")))
    # Lot 17 : vérifie aussi, dans l'historique GitLab, qui a posé status::todo et qui a modifié
    # en dernier la description et le titre. false = contrôle de l'auteur seul.
    issue_provenance_check: bool = field(
        default_factory=lambda: env_flags.env_bool("ISSUE_PROVENANCE_CHECK", True)
    )
    # V2-L12: opt-in only. The dedicated PA release identity does not widen
    # ALLOWED_AUTHORS; real GitLab evidence and human approval are prerequisites.
    admission_dependency_check: str = field(
        default_factory=lambda: os.environ.get("ADMISSION_DEPENDENCY_CHECK", "log").strip().lower())
    admission_guard: str = field(default_factory=lambda: os.environ.get("ADMISSION_GUARD", "off").strip().lower())
    admission_legacy_policy: str = field(
        default_factory=lambda: os.environ.get("ADMISSION_LEGACY_POLICY", "allow").strip().lower())
    admission_release_authors: list[str] = field(
        default_factory=lambda: _parse_csv(os.environ.get("ADMISSION_PA_RELEASE_AUTHORS")))
    admission_one_active_per_repo: bool = field(
        default_factory=lambda: env_flags.env_bool("ADMISSION_ONE_ACTIVE_PER_REPO", True))
    # V2-L14A: observation only until approval and historical reconciliation.
    origin_budget: str = field(default_factory=lambda: os.environ.get("ORIGIN_BUDGET", "off").strip().lower())
    origin_budget_dir: str = field(default_factory=lambda: os.environ.get("ORIGIN_BUDGET_DIR", ""))
    origin_budget_limits: str = field(default_factory=lambda: os.environ.get("ORIGIN_BUDGET_LIMITS", ""))
    gitlab_token: str = field(default_factory=lambda: os.environ.get("GITLAB_TOKEN", ""))
    # Tracker des issues : "gitlab" (défaut), "jira" (Cloud ou Data Center) ou "github" (issues GitHub.com, dépôt
    # GITHUB_ISSUES_REPO, jeton GITHUB_TOKEN). Sur Jira et GitHub, les statuts restent des labels.
    issue_tracker: str = field(default_factory=lambda: os.environ.get("ISSUE_TRACKER", "").strip().lower() or "gitlab")
    github_issues_repo: str = field(default_factory=lambda: os.environ.get("GITHUB_ISSUES_REPO", "").strip())
    jira_url: str = field(default_factory=lambda: os.environ.get("JIRA_URL", "").strip())
    jira_project: str = field(default_factory=lambda: os.environ.get("JIRA_PROJECT", "").strip())
    jira_email: str = field(default_factory=lambda: os.environ.get("JIRA_EMAIL", "").strip())
    jira_token: str = field(default_factory=lambda: os.environ.get("JIRA_TOKEN", ""))
    # Trackers de tâches externes (distincts des forges de code).
    linear_api_key: str = field(default_factory=lambda: os.environ.get("LINEAR_API_KEY", ""))
    linear_team_key: str = field(default_factory=lambda: os.environ.get("LINEAR_TEAM_KEY", "").strip().upper())
    linear_team_id: str = field(default_factory=lambda: os.environ.get("LINEAR_TEAM_ID", "").strip())
    azure_boards_token: str = field(default_factory=lambda: os.environ.get("AZURE_BOARDS_TOKEN", ""))
    trello_key: str = field(default_factory=lambda: os.environ.get("TRELLO_KEY", "").strip())
    trello_token: str = field(default_factory=lambda: os.environ.get("TRELLO_TOKEN", ""))
    trello_board_id: str = field(default_factory=lambda: os.environ.get("TRELLO_BOARD_ID", "").strip())
    asana_token: str = field(default_factory=lambda: os.environ.get("ASANA_TOKEN", ""))
    asana_project_gid: str = field(default_factory=lambda: os.environ.get("ASANA_PROJECT_GID", "").strip())
    asana_status_tags: tuple[str, str, str, str] = field(default_factory=lambda: (
        os.environ.get("ASANA_TODO_TAG_GID", "").strip(),
        os.environ.get("ASANA_IN_PROGRESS_TAG_GID", "").strip(),
        os.environ.get("ASANA_TO_TEST_TAG_GID", "").strip(),
        os.environ.get("ASANA_ERROR_TAG_GID", "").strip()))
    clickup_token: str = field(default_factory=lambda: os.environ.get("CLICKUP_TOKEN", ""))
    clickup_list_id: str = field(default_factory=lambda: os.environ.get("CLICKUP_LIST_ID", "").strip())
    # Repos de CODE hébergés sur GitHub (sous-ensemble de GITLAB_REPOS, séparés par des virgules) : clone/push et
    # Pull Requests y vont ; les issues et leurs statuts restent sur GitLab. Propriétaire par défaut : GITLAB_NAMESPACE.
    github_repos: list[str] = field(default_factory=lambda: [r.strip() for r in os.environ.get("GITHUB_REPOS", "").split(",") if r.strip()])
    github_owner: str = field(default_factory=lambda: os.environ.get("GITHUB_OWNER", "").strip())
    github_token: str = field(default_factory=lambda: os.environ.get("GITHUB_TOKEN", ""))
    # Bitbucket Cloud : troisième forge de CODE, distincte du tracker d’issues.
    bitbucket_repos: list[str] = field(default_factory=lambda: [r.strip() for r in os.environ.get("BITBUCKET_REPOS", "").split(",") if r.strip()])
    bitbucket_workspace: str = field(default_factory=lambda: os.environ.get("BITBUCKET_WORKSPACE", "").strip())
    bitbucket_token: str = field(default_factory=lambda: os.environ.get("BITBUCKET_TOKEN", ""))
    # Gitea/Forgejo : serveur HTTPS configurable, username Git + jeton API distinct.
    gitea_repos: list[str] = field(default_factory=lambda: _parse_csv(os.environ.get("GITEA_REPOS")))
    gitea_url: str = field(default_factory=lambda: os.environ.get("GITEA_URL", "").strip())
    gitea_owner: str = field(default_factory=lambda: os.environ.get("GITEA_OWNER", "").strip())
    gitea_username: str = field(default_factory=lambda: os.environ.get("GITEA_USERNAME", "").strip())
    gitea_token: str = field(default_factory=lambda: os.environ.get("GITEA_TOKEN", ""))
    # Azure DevOps Services : un projet par configuration, plusieurs dépôts.
    azure_repos: list[str] = field(default_factory=lambda: _parse_csv(os.environ.get("AZURE_REPOS")))
    azure_organization: str = field(default_factory=lambda: os.environ.get("AZURE_ORGANIZATION", "").strip())
    azure_project: str = field(default_factory=lambda: os.environ.get("AZURE_PROJECT", "").strip())
    azure_token: str = field(default_factory=lambda: os.environ.get("AZURE_TOKEN", ""))
    # Branche de base (checkout/pull/merge) et cible des MR, sauf si GITLAB_REPOS en précise une.
    default_branch: str = field(
        default_factory=lambda: os.environ.get("GIT_DEFAULT_BRANCH", "").strip() or "main"
    )

    # --- Notifications supplémentaires (optionnelles, désactivées par défaut) ---
    slack_webhook_url: str = field(default_factory=lambda: os.environ.get("SLACK_WEBHOOK_URL", "").strip())
    resend_api_key: str = field(default_factory=lambda: os.environ.get("RESEND_API_KEY", "").strip())
    email_from: str = field(default_factory=lambda: os.environ.get("EMAIL_FROM", "").strip())
    email_to: list[str] = field(default_factory=lambda: _parse_csv(os.environ.get("EMAIL_TO")))

    # --- Telegram ---
    telegram_bot_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", ""))
    # Au-delà de ce nombre de messages envoyés dans UN run, les suivants sont
    # supprimés (le récap de fin de run passe toujours, lui, voir pipeline.py).
    # Vide/0 = pas de limite.
    telegram_max_messages_per_run: int | None = field(
        default_factory=lambda: _parse_optional_positive_int(
            os.environ.get("TELEGRAM_MAX_MESSAGES_PER_RUN"), default=5
        )
    )
    # Pour watchdog.py : délai minimum entre deux alertes "silence radio"
    # consécutives tant que la panne persiste (évite une alerte toutes les
    # 15 min pendant des heures si le cron du watchdog tourne fréquemment).
    watchdog_alert_cooldown_sec: int = field(
        default_factory=lambda: int(os.environ.get("WATCHDOG_ALERT_COOLDOWN_SEC", "3600"))
    )

    # --- Logs ---
    log_base_url: str = field(
        default_factory=lambda: os.environ.get("LOG_BASE_URL", DEFAULT_LOG_BASE_URL)
    )
    log_retention_days: int = 7

    # --- Merge requests ---
    # mr_draft : passe le champ API GitLab `draft: true/false`.
    # mr_draft_prefix : texte ajouté devant le titre de la MR quand mr_draft
    # est actif (en plus du champ API — certaines vues/outils ne montrent pas
    # toujours le badge "Draft" tiré du champ API seul). Mettre "" pour ne
    # rien ajouter au titre tout en gardant le champ API actif.
    mr_draft: bool = field(
        default_factory=lambda: env_flags.env_bool("MR_DRAFT", True)
    )
    mr_draft_prefix: str = field(
        default_factory=lambda: os.environ.get("MR_DRAFT_PREFIX", "Draft: ")
    )

    # --- Sélection du lot de tâches ---
    max_group_size: int = setting("config.max_group_size", 5)

    # --- Mode test : n'effectue aucune action distante mutante (push, statut
    # GitLab, note, MR, Telegram) — logue ce qui AURAIT été fait. ---
    dry_run: bool = field(
        default_factory=lambda: env_flags.env_bool("DRY_RUN", False)
    )

    # --- Lot 50 : profil de sécurité explicite (SECURITY_PROFILE) ---
    # dev (défaut) : les protections restent conseillées et AFFICHÉES (lot 29),
    #   jamais imposées — essais et développement, rétrocompatible.
    # test : mode test explicite et isolé — DRY_RUN=true est EXIGÉ (aucune
    #   action distante mutante) ; DRY_RUN=false avec ce profil est refusé.
    # production : les protections obligatoires sont VÉRIFIÉES au démarrage,
    #   avant tout accès GitLab (check_profile_enforcement dans config_check) :
    #   auteurs d'issues, provenance, scan de secrets bloquant, réseau filtré
    #   avec proxy RÉELLEMENT configuré, AgentShield bloquant, permissions de
    #   l'agent, hooks git désactivés, pas de contournement /proc, publication
    #   contrôlée. Une protection absente, invalide ou explicitement désactivée
    #   REFUSE le démarrage (exit 4) au lieu d'un simple avertissement.
    security_profile: str = field(
        default_factory=lambda: env_flags.env_choice(
            "SECURITY_PROFILE", "dev", ("dev", "production", "test")
        )
    )

    # --- Chemins ---
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "/data")))
    # Lot 1 : verrou, heartbeat, historique et issues rejetées hors du volume monté par l'agent.
    # Vide : DATA_DIR (comportement historique). Les logs restent dans DATA_DIR (E2E de tâche).
    state_dir: Path | None = field(
        default_factory=lambda: Path(v) if (v := os.environ.get("STATE_DIR", "").strip()) else None
    )

    # --- Lot interne 49 (L41-0) : tâche fichier et livraison locale ---
    # Plafond de taille (octets) d'un fichier de tâche (--task-file, puis source
    # files L41-2). Un fichier plus gros est refusé AVANT tout démarrage.
    task_file_max_bytes: int = field(
        default_factory=lambda: int(os.environ.get("TASK_FILE_MAX_BYTES", "65536"))
    )
    # Racine autorisée des fichiers de tâches (L41-0 : borne les chemins acceptés
    # par --task-file ; L41-2 : dossier de la source files, hors des dépôts).
    # Défaut : <DATA_DIR>/tasks.
    tasks_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get("TASKS_DIR", "").strip()
            or Path(os.environ.get("DATA_DIR", "/data")) / "tasks"
        )
    )

    # --- Dead man's switch (alerte "silence radio") ---
    # Âge maximum toléré (secondes) du fichier heartbeat avant que watchdog.py
    # ne déclenche une alerte Telegram. Doit être notablement plus grand que
    # l'intervalle du cron du pipeline lui-même (ex: cron toutes les 10 min +
    # un run qui peut durer jusqu'à ~30-40 min avec l'auto-correction => une
    # marge de 2h absorbe les variations normales sans fausse alerte).
    heartbeat_max_age_sec: int = field(
        default_factory=lambda: int(os.environ.get("HEARTBEAT_MAX_AGE_SEC", "7200"))
    )

    # --- Historique des runs ---
    history_max_bytes: int = field(
        default_factory=lambda: int(os.environ.get("HISTORY_MAX_BYTES", str(8 * 1024 * 1024)))
    )
    history_record_max_bytes: int = field(
        default_factory=lambda: int(os.environ.get("HISTORY_RECORD_MAX_BYTES", str(512 * 1024)))
    )

    # Nombre max d'enregistrements conservés (le plus ancien est purgé au-delà).
    # <= 0 = plafond en nombre désactivé ; limite en octets toujours active.
    history_max_records: int = field(
        default_factory=lambda: int(os.environ.get("HISTORY_MAX_RECORDS", "1000"))
    )

    # --- Verrou anti-exécution concurrente ---
    # Un verrou plus vieux que ce seuil est considéré périmé (ex : ancien run
    # planté sans libérer le verrou) et remplacé automatiquement. Doit rester
    # nettement au-dessus de la durée max d'un run réel (timeout_dev_sec +
    # test_fix_max_total_sec cumulés sur plusieurs repos), sous peine de
    # remplacer le verrou d'un run encore légitimement en cours.
    lock_stale_minutes: int = field(
        default_factory=lambda: int(os.environ.get("LOCK_STALE_MINUTES", "120"))
    )

    # --- Lot 37 : limite de débit (IA ou API GitLab) ---
    # Une tâche qui échoue sur une limite de débit est remise en status::todo (et non
    # status::error) : elle sera reprise par un run ultérieur — le travail déjà fait
    # reste sur la branche, reprenable avec --issue N --resume (lot 32).
    # Anti-boucle : au plus rate_limit_requeue_max remises en file par issue et par
    # fenêtre de 6 h (opencode_pipeline/rate_limit.WINDOW_SEC) — au-delà, retour à
    # status::error ; et une issue remise en file n'est reprise au plus tôt qu'après
    # rate_limit_backoff_sec secondes.
    rate_limit_requeue_max: int = field(
        default_factory=lambda: int(os.environ.get("TASK_RATE_LIMIT_REQUEUE_MAX", "3"))
    )
    rate_limit_backoff_sec: int = field(
        default_factory=lambda: int(os.environ.get("TASK_RATE_LIMIT_BACKOFF_SEC", "600"))
    )

    # --- Lot 40 : contrôle de publication (intégrité des tests et du code publié) ---
    # Avant le push, le diff publié est classé (tests, config de test, scripts de
    # validation, CI, dépendances, sensible). "additions" (défaut, lot 60) : dans un
    # fichier de test existant, les ajouts purs (aucune ligne existante retirée,
    # réordonnée ou modifiée) sont signalés sans blocage ; toucher une ligne
    # existante bloque. "block" : mode strict du lot 40 (toucher un test existant
    # bloque, simples ajouts compris). "allow" : comportement historique (signal
    # sans blocage, choix explicite de l'opérateur). Toute autre valeur vaut
    # "block" (échec fermé) et est signalée par --check-config.
    publish_test_change_mode: str = field(
        default_factory=lambda: os.environ.get("PUBLISH_TEST_CHANGE_MODE", "additions").strip().lower()
    )
    # Globs fnmatch (l'étoile traverse les dossiers) des chemins AUTORISÉS malgré le
    # blocage, séparés par des virgules (ex. "tests/legacy/**,docs/*.md"). Jamais appliqué
    # aux fichiers sensibles ni aux chemins inhabituels (liens symboliques, sous-modules...).
    publish_test_change_allowed_paths: list[str] = field(
        default_factory=lambda: _parse_paths(os.environ.get("PUBLISH_TEST_CHANGE_ALLOWED_PATHS"))
    )
    # Empreinte du contenu : l'arbre indexé après les tests est revérifié dans
    # commit_and_push juste avant le commit ; toute modification du dépôt entre les deux
    # invalide la validation (rien n'est poussé). false = contournement EXPLICITE,
    # signalé par --check-config.
    publish_integrity_check: bool = field(
        default_factory=lambda: env_flags.env_bool("PUBLISH_INTEGRITY_CHECK", True)
    )

    # --- Intégration ECC (github.com/affaan-m/ECC) ---
    # Désactivée par défaut. Voir opencode_pipeline/ecc.py et le README
    # (section « Intégration ECC »). Chaque capacité s'active séparément ;
    # toutes passent par run_task() — rien ne contourne les garde-fous existants.
    ecc_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_ENABLED", False)
    )
    # minimal | standard | strict (valeurs d'ECC), transmis à opencode.
    ecc_hook_profile: str = field(
        default_factory=lambda: os.environ.get("ECC_HOOK_PROFILE", "strict")
    )
    ecc_use_plan_skill: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_USE_PLAN_SKILL", True)
    )
    ecc_use_tdd_workflow: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_USE_TDD_WORKFLOW", True)
    )
    # Relecture informative après les tests, en lecture seule (modifications annulées).
    ecc_code_review_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_CODE_REVIEW_ENABLED", False)
    )
    # Revue de sécurité (/security) du diff, après les tests, en lecture seule. Informative ;
    # si BLOCKING=true, un VERDICT: FAIL explicite bloque le push (garde-fou best-effort fondé
    # sur un LLM : ce n'est PAS une frontière de sécurité).
    ecc_security_review_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_SECURITY_REVIEW_ENABLED", False)
    )
    ecc_security_review_blocking: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_SECURITY_REVIEW_BLOCKING", False)
    )
    # En mode strict, une revue ECC activée doit réellement aboutir et produire
    # VERDICT: PASS ; erreur, timeout ou verdict absent = blocage (fail closed).
    ecc_reviews_fail_closed: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_REVIEWS_FAIL_CLOSED", False)
    )
    # V2-L11A: activation refusée tant que l'exécuteur confiné n'est pas qualifié.
    ecc_parallel_audits: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_PARALLEL_AUDITS", False)
    )
    # Une revue ECC qui bloque par un VERDICT: FAIL EXPLICITE déclenche au plus N corrections IA ; toute la chaîne
    # (tests, critères, Semgrep/Trivy, secrets, revues) est ensuite relancée sur le nouveau contenu. 0 = refuser
    # directement. Sans effet pour une revue en erreur, expirée ou sans verdict (rien à corriger).
    ecc_review_fix_max_attempts: int = field(
        default_factory=lambda: max(0, int(os.environ.get("ECC_REVIEW_FIX_MAX_ATTEMPTS", "1")))
    )
    # Message de commit au format Conventional Commits (convention d'ECC), généré par l'IA
    # en lecture seule ; repli sur la description de la tâche si la réponse est inutilisable.
    ecc_commit_message_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_COMMIT_MESSAGE_ENABLED", False)
    )
    # Relecture et revue de sécurité lancées comme VRAIES commandes ECC
    # (`opencode run --command code-review|security` -> agents code-reviewer / security-reviewer).
    # false : simple prompt sans commande — à choisir si ECC n'est pas installé pour OpenCode
    # (sinon `--command` échoue et la relecture est notée « n'a pas abouti »). Voir --check-config.
    ecc_invoke_commands: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_INVOKE_COMMANDS", True)
    )
    # Timeout des appels IA secondaires (relecture, sécurité, message de commit) — volontairement plus court que timeout_dev_sec :
    # un appel ponctuel, pas l'implémentation complète d'une tâche.
    ecc_secondary_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("ECC_SECONDARY_TIMEOUT_SEC", "180"))
    )

    # Lot 31 : modèles IA dédiés aux actions ECC. Vide/non posé = modèle historique
    # de l'action (model_dev pour la relecture, la revue de sécurité et le message
    # de commit ; model_fix pour /build-fix) : comportement par défaut strictement
    # inchangé. Priorité par action : ECC_MODEL_<ACTION> > ECC_MODEL > modèle
    # historique — voir ecc_model_for() dans ecc.py.
    ecc_model: str | None = field(
        default_factory=lambda: os.environ.get("ECC_MODEL", "").strip() or None
    )
    ecc_model_security: str | None = field(
        default_factory=lambda: os.environ.get("ECC_MODEL_SECURITY", "").strip() or None
    )
    ecc_model_review: str | None = field(
        default_factory=lambda: os.environ.get("ECC_MODEL_REVIEW", "").strip() or None
    )
    ecc_model_commit_message: str | None = field(
        default_factory=lambda: os.environ.get("ECC_MODEL_COMMIT_MESSAGE", "").strip() or None
    )
    ecc_model_build_fix: str | None = field(
        default_factory=lambda: os.environ.get("ECC_MODEL_BUILD_FIX", "").strip() or None
    )

    # --- Critères d'acceptation (section « ## Critères d'acceptation » de l'issue) ---
    # Tests verts -> passe IA en lecture seule qui juge chaque critère ; critère non satisfait -> correction
    # automatique (ACCEPTANCE_FIX_MAX_ATTEMPTS) puis, s'il en reste, aucun commit. Sans critères : aucun effet.
    acceptance_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ACCEPTANCE_ENABLED", True)
    )
    acceptance_fix_max_attempts: int = field(
        default_factory=lambda: max(0, int(os.environ.get("ACCEPTANCE_FIX_MAX_ATTEMPTS", "1")))
    )
    # true : un critère « unverifiable » bloque aussi le commit (par défaut il est seulement signalé).
    acceptance_strict: bool = field(
        default_factory=lambda: env_flags.env_bool("ACCEPTANCE_STRICT", False)
    )
    acceptance_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("ACCEPTANCE_TIMEOUT_SEC", "600"))
    )
    # Vide = MODEL_DEV.
    model_acceptance: str = field(
        default_factory=lambda: os.environ.get("ACCEPTANCE_MODEL")
        or os.environ.get("MODEL_DEV")
        or "glm-flash/glm-5.3-flash"
    )

    # --- Contrôles de sécurité Semgrep (SAST) et Trivy (dépendances, IaC) avant commit ---
    # Les deux outils tournent dans le service `scanner` (docker-compose.scanner.yml), jamais dans le pipeline
    # ni dans le conteneur de l'IA. Désactivés par défaut. Voir security_scan.py.
    semgrep_enabled: bool = field(default_factory=lambda: env_flags.env_bool("SEMGREP_ENABLED", False))
    trivy_enabled: bool = field(default_factory=lambda: env_flags.env_bool("TRIVY_ENABLED", False))
    scanner_runner_url: str = field(default_factory=lambda: os.environ.get("SCANNER_RUNNER_URL", "").strip().rstrip("/"))
    # « changed » : seuls les constats sur des fichiers modifiés par la tâche bloquent ; « all » : tout le dépôt.
    security_scan_scope: str = field(
        default_factory=lambda: os.environ.get("SECURITY_SCAN_SCOPE", "").strip().lower() or "changed"
    )
    security_fix_max_attempts: int = field(
        default_factory=lambda: max(0, int(os.environ.get("SECURITY_FIX_MAX_ATTEMPTS", "1")))
    )
    security_scan_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("SECURITY_SCAN_TIMEOUT_SEC", "900"))
    )
    # true : outil indisponible, timeout ou sortie illisible = pas de commit (échec fermé). false : avertissement.
    security_scan_blocking: bool = field(default_factory=lambda: env_flags.env_bool("SECURITY_SCAN_BLOCKING", True))
    # Règles du registre officiel Semgrep (--config), séparées par des virgules.
    semgrep_config: str = field(
        default_factory=lambda: os.environ.get("SEMGREP_CONFIG", "").strip() or "p/default"
    )
    # Sévérités Semgrep qui bloquent : parmi ERROR, WARNING, INFO.
    semgrep_block_severities: str = field(
        default_factory=lambda: os.environ.get("SEMGREP_BLOCK_SEVERITIES", "").strip().upper() or "ERROR"
    )
    # Sévérités Trivy qui bloquent (et sont recherchées) : parmi LOW, MEDIUM, HIGH, CRITICAL.
    trivy_severity: str = field(
        default_factory=lambda: os.environ.get("TRIVY_SEVERITY", "").strip().upper() or "HIGH,CRITICAL"
    )
    # Parmi vuln, misconfig. Les secrets restent traités par gitleaks (SECRET_SCAN_*).
    trivy_scanners: str = field(
        default_factory=lambda: os.environ.get("TRIVY_SCANNERS", "").strip().lower() or "vuln,misconfig"
    )
    trivy_ignore_unfixed: bool = field(default_factory=lambda: env_flags.env_bool("TRIVY_IGNORE_UNFIXED", True))

    # --- Revue de conception avant implémentation (issues portant le label DESIGN_REVIEW_LABEL) ---
    # Un plan est écrit par une passe IA en lecture seule, relu par des reviewers à session neuve, révisé au plus
    # DESIGN_REVIEW_MAX_CYCLES fois ; un finding critique/élevé restant refuse la tâche AVANT tout code. Désactivée par défaut.
    design_review_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("DESIGN_REVIEW_ENABLED", False)
    )
    # Exige la revue EGM/Goldfish pour chaque tâche, pas seulement celles portant
    # le label design::required. Échec fermé si le plan ou un reviewer est indisponible.
    design_review_required: bool = field(
        default_factory=lambda: env_flags.env_bool("DESIGN_REVIEW_REQUIRED", False)
    )
    # Le plan est produit par la vraie commande ECC /plan (ECC_ENABLED et ECC_INVOKE_COMMANDS requis). Si sa sortie
    # n'est pas lisible (marqueurs PLAN_DEBUT/PLAN_FIN absents), une passe de plan ordinaire est refaite : les
    # relectures qui suivent restent obligatoires. false : toujours la passe ordinaire.
    design_review_use_ecc_plan: bool = field(
        default_factory=lambda: env_flags.env_bool("DESIGN_REVIEW_USE_ECC_PLAN", True)
    )
    design_review_max_cycles: int = field(
        default_factory=lambda: max(0, int(os.environ.get("DESIGN_REVIEW_MAX_CYCLES", "1")))
    )
    design_review_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("DESIGN_REVIEW_TIMEOUT_SEC", "600"))
    )
    # Clés parmi design, requirements, security (ordre d'exécution, un reviewer à la fois).
    design_review_reviewers: str = field(
        default_factory=lambda: os.environ.get("DESIGN_REVIEW_REVIEWERS", "").strip() or "design,requirements,security"
    )
    # Vide = MODEL_DEV.
    model_design: str = field(
        default_factory=lambda: os.environ.get("DESIGN_REVIEW_MODEL")
        or os.environ.get("MODEL_DEV")
        or "glm-flash/glm-5.3-flash"
    )
    # Modèle propre à chaque relecteur ; vide = model_design (comportement historique inchangé).
    # Un relecteur d'une autre famille que le concepteur apporte un regard réellement indépendant.
    design_review_reviewer_models: dict[str, str] = field(
        default_factory=lambda: {
            name: value
            for name, value in (
                ("design", os.environ.get("DESIGN_REVIEW_MODEL_DESIGN", "").strip()),
                ("requirements", os.environ.get("DESIGN_REVIEW_MODEL_REQUIREMENTS", "").strip()),
                ("security", os.environ.get("DESIGN_REVIEW_MODEL_SECURITY", "").strip()),
            )
            if value
        }
    )

    def design_model_for(self, reviewer: str | None = None) -> str:
        """Modèle d'un appel de conception : celui du relecteur s'il en a un, sinon model_design."""
        return self.design_review_reviewer_models.get(reviewer or "", "") or self.model_design

    # /build-fix d'ECC (agent build-error-resolver) pour l'auto-correction des repos node/angular.
    # Si la commande échoue, la tentative est rejouée avec le prompt de correction MODEL_FIX.
    ecc_build_fix_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_BUILD_FIX_ENABLED", False)
    )
    # AgentShield : scan déterministe de tous les repos avant chaque tâche IA.
    ecc_agentshield_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_AGENTSHIELD_ENABLED", False)
    )
    # true : un constat CRITIQUE ou un scan indisponible/invalide bloque la tâche.
    ecc_agentshield_blocking: bool = field(
        default_factory=lambda: env_flags.env_bool("ECC_AGENTSHIELD_BLOCKING", True)
    )
    ecc_agentshield_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("ECC_AGENTSHIELD_TIMEOUT_SEC", "120"))
    )

    # Recherche de secrets dans le diff indexé avant le push (gitleaks, lot 15).
    secret_scan_enabled: bool = field(
        default_factory=lambda: env_flags.env_bool("SECRET_SCAN_ENABLED", True)
    )
    # true : secret trouvé OU scan impossible → rien n'est poussé (status::error).
    secret_scan_blocking: bool = field(
        default_factory=lambda: env_flags.env_bool("SECRET_SCAN_BLOCKING", True)
    )
    secret_scan_timeout_sec: int = field(
        default_factory=lambda: int(os.environ.get("SECRET_SCAN_TIMEOUT_SEC", "120"))
    )
    # Réseau sortant filtré (lot 15) : true → --check-config échoue et le run est refusé sans proxy.
    egress_proxy_required: bool = field(
        default_factory=lambda: env_flags.env_bool("EGRESS_PROXY_REQUIRED", False)
    )
    egress_probe_allowed: str = field(default_factory=lambda: os.environ.get("EGRESS_PROBE_ALLOWED", "").strip())
    egress_probe_denied: str = field(default_factory=lambda: os.environ.get("EGRESS_PROBE_DENIED", "example.com").strip())

    # Lot 29 (R1) : en mono-conteneur, l'échec de la protection /proc (PR_SET_DUMPABLE=0)
    # REFUSE le run — c'était un simple avertissement. true = contournement EXPLICITE
    # (développement hors Linux, noyau restreint) : simple avertissement, comme avant le
    # lot 29. Le mode agent (lot 16) est exempté d'office : le code non fiable y tourne
    # dans l'autre conteneur, /proc local n'est plus la frontière.
    allow_unprotected_proc: bool = field(
        default_factory=lambda: env_flags.env_bool("ALLOW_UNPROTECTED_PROC", False)
    )

    def __post_init__(self) -> None:
        if self.scoped_issue_recovery and (self.issue_tracker != "gitlab" or not self.repo_scope_skip
                                           or len(self.repo_names()) != 1):
            raise ValueError("SCOPED_ISSUE_RECOVERY exige GitLab, REPO_SCOPE_SKIP et un seul dépôt")
        # V2-L13 candidate: a value above 1 must never silently enable concurrency.
        if os.environ.get("MAX_PARALLEL_REPOS", "1") != "1":
            raise ValueError("MAX_PARALLEL_REPOS : parallélisme de production non qualifié")
        if self.ecc_parallel_audits:
            raise ValueError("ECC_PARALLEL_AUDITS : exécuteur parallèle non qualifié")
        if self.origin_budget not in {"off", "log"}:
            raise ValueError("ORIGIN_BUDGET : off/log uniquement ; enforce non qualifié")
        if self.origin_budget == "log" and self.issue_tracker != "gitlab":
            raise ValueError("ORIGIN_BUDGET log exige le tracker GitLab")
        if self.admission_dependency_check not in {"off", "log"}:
            raise ValueError("ADMISSION_DEPENDENCY_CHECK doit valoir off ou log")
        if self.admission_guard not in {"off", "log", "enforce"}:
            raise ValueError("ADMISSION_GUARD doit valoir off, log ou enforce")
        if self.admission_legacy_policy not in {"allow", "deny"}:
            raise ValueError("ADMISSION_LEGACY_POLICY doit valoir allow ou deny")
        if self.admission_guard != "off" and self.issue_tracker != "gitlab":
            raise ValueError("ADMISSION_GUARD exige le tracker GitLab")
        if self.admission_guard == "enforce" and (
                not self.allowed_authors or not self.issue_provenance_check or not self.admission_release_authors):
            raise ValueError("ADMISSION_GUARD enforce exige ALLOWED_AUTHORS, provenance et identité PA dédiée")
        selections = {"GITHUB_REPOS": self.github_repos, "BITBUCKET_REPOS": self.bitbucket_repos,
                      "GITEA_REPOS": self.gitea_repos, "AZURE_REPOS": self.azure_repos}
        seen: dict[str, str] = {}
        for var, names in selections.items():
            for name in names:
                if name in seen:
                    raise ValueError(f"Dépôt déclaré simultanément dans {seen[name]} et {var}")
                seen[name] = var
        self.gitlab_url = normalize_gitlab_url(self.gitlab_url)
        if self.gitea_url:
            try:
                self.gitea_url = normalize_gitlab_url(self.gitea_url)
            except ValueError:
                raise ValueError("GITEA_URL : adresse HTTPS sans identifiants attendue") from None
        self.log_base_url = normalize_log_base_url(self.log_base_url)
        if not 1024 <= self.history_max_bytes <= 64 * 1024 * 1024:
            raise ValueError("HISTORY_MAX_BYTES doit être entre 1024 et 67108864")
        if not 256 <= self.history_record_max_bytes <= min(self.history_max_bytes, 1024 * 1024):
            raise ValueError("HISTORY_RECORD_MAX_BYTES doit être entre 256 et min(HISTORY_MAX_BYTES, 1048576)")
        # Lot 50 : les booléens lus hors de cette classe par les lecteurs runtime
        # (agent_permissions, procgroup, opencode_runner) sont validés au MÊME
        # moment que le reste de la configuration : une valeur malformée refuse
        # le démarrage ici (exit 1, message sans écho de valeur) au lieu d'être
        # interprétée par le dialecte local d'un lecteur en plein run.
        # Lot 67 : même rempart étendu aux opt-ins lot 37 du précontrôle et de
        # --check-config (sondes modèle/Chromium, intégrité du dossier ECC).
        for name, default in (
            ("AGENT_PERMISSIONS_ENABLED", True),
            ("AGENT_ALLOW_GIT_WRITE", False),
            ("PIPELINE_AGENT_RULES", True),
            ("PIPELINE_GIT_HOOKS", False),
            ("PIPELINE_KILL_ESCAPED", True),
            # Lot 73 : confinement cgroup des commandes (tenté quand disponible ;
            # PIPELINE_CGROUP_ROOT déplace la racine, aucune validation de chemin ici).
            ("PIPELINE_CGROUP_KILL", True),
            # Lot 84 (bloquant sécurité n°4) : exigence du cgroup pour les commandes de
            # l'agent — true (défaut) refuse de les lancer sans filet (CgroupRequiredError).
            ("PIPELINE_CGROUP_REQUIRED", True),
            ("OPENCODE_FAIL_FAST", True),
            # Lot 67 : les trois opt-ins lot 37 relus par le précontrôle et
            # --check-config rejoignent le même rempart — « on » vaut vrai comme
            # promis par le dialecte, et une valeur malformée refuse le démarrage
            # ici au lieu d'être ignorée en silence par un lecteur local.
            ("MODEL_PROBE_ENABLED", False),
            ("CHROMIUM_PROBE_ENABLED", False),
            ("ECC_INTEGRITY_CHECK", False),
            # Lot 68 : l'affichage de débogage (lot 30) rejoint le même rempart —
            # c'était le dernier lecteur indulgent documenté (README « Lot 50 ») :
            # une valeur malformée était ignorée en silence (faux « éteint »),
            # elle refuse désormais le démarrage comme toute autre valeur hors
            # dialecte. Défaut inchangé : absent ou vide = désactivé.
            ("SHOW_COMMANDS", False),
            # Mode développement (devmode.py) et correction IA sur timeout des tests
            # (autocorrect.py) : mêmes règles strictes que les autres drapeaux.
            ("DEV_MODE", False),
            ("AUTOCORRECT_ON_TIMEOUT", False),
        ):
            env_flags.env_bool(name, default)

        # Lot 73 : liste blanche d'env — les noms explicitement autorisés via
        # PIPELINE_AGENT_ENV_ALLOW_EXTRA doivent être des noms de variables valides :
        # une faute de frappe (virgule manquante, tiret) refuse le démarrage au lieu
        # d'être ignorée en silence (l'autorisation ne s'appliquerait pas).
        for name in hardening.allow_extra_env_names():
            if not hardening.ENV_NAME_RE.fullmatch(name):
                raise ValueError(
                    "PIPELINE_AGENT_ENV_ALLOW_EXTRA : nom de variable invalide "
                    "(séparer par des virgules, sans valeur — noms A_Z_09 uniquement)"
                )

        # Lot 69 : fallback de modèles — validation fail-closed (import local :
        # model_fallback importe opencode_runner, jamais config — aucun cycle,
        # et le couplage reste charge-paresseusement).
        from .model_fallback import CATEGORIES, DEFAULT_FALLBACK_CATEGORIES

        if self.model_fallback_categories:
            inconnues = [c for c in self.model_fallback_categories if c not in CATEGORIES]
            if inconnues:
                raise ValueError(
                    "MODEL_FALLBACK_CATEGORIES : catégorie inconnue (catégories valides : "
                    f"{', '.join(sorted(CATEGORIES))})"
                )
            self.model_fallback_categories = tuple(dict.fromkeys(self.model_fallback_categories))
        else:
            self.model_fallback_categories = tuple(sorted(DEFAULT_FALLBACK_CATEGORIES))
        if self.model_fallback_max_retries_transient < 0:
            raise ValueError("MODEL_FALLBACK_MAX_RETRIES_TRANSIENT : doit être >= 0")
        if self.model_fallback_backoff_base_sec <= 0 or self.model_fallback_backoff_max_sec <= 0:
            raise ValueError(
                "MODEL_FALLBACK_BACKOFF_BASE_SEC / MODEL_FALLBACK_BACKOFF_MAX_SEC : doivent être > 0"
            )
        if self.model_fallback_rate_limit_wait_sec < 0:
            raise ValueError("MODEL_FALLBACK_RATE_LIMIT_WAIT_SEC : doit être >= 0")
        if self.model_fallback_enabled:
            if not any(m.strip() for m in self.model_fallback_chain):
                raise ValueError(
                    "MODEL_FALLBACK_ENABLED=true exige MODEL_FALLBACK_CHAIN non vide "
                    "(liste ordonnée des modèles de secours) — sinon laisser "
                    "MODEL_FALLBACK_ENABLED=false"
                )
            if any(not m.strip() for m in self.model_fallback_chain):
                raise ValueError("MODEL_FALLBACK_CHAIN : nom de modèle vide dans la liste")
            if len(set(self.model_fallback_chain)) != len(self.model_fallback_chain):
                raise ValueError("MODEL_FALLBACK_CHAIN : doublon dans la liste de secours")

    @property
    def gitlab_base_url(self) -> str:
        # Revalider si un appelant modifie la config après construction.
        return normalize_gitlab_url(self.gitlab_url)

    @property
    def gitlab_api_url(self) -> str:
        return api_url(self.gitlab_base_url)

    @property
    def gitlab_host(self) -> str:
        return urlsplit(self.gitlab_base_url).hostname or ""

    @property
    def gitlab_port(self) -> int:
        return urlsplit(self.gitlab_base_url).port or 443

    @property
    def state_root(self) -> Path:
        """Dossier des fichiers de contrôle du pipeline : STATE_DIR, ou DATA_DIR à défaut."""
        return self.state_dir if self.state_dir is not None else self.data_dir

    @property
    def log_dir(self) -> Path:
        return self.data_dir / ".pipeline-logs"

    @property
    def lock_file(self) -> Path:
        return self.state_root / ".pipeline-lock"

    @property
    def heartbeat_file(self) -> Path:
        return self.state_root / ".pipeline-heartbeat"

    @property
    def rejected_issues_file(self) -> Path:
        """Issues déjà signalées comme rejetées (auteur non autorisé) : évite de
        renotifier la même chose à chaque run."""
        return self.state_root / ".pipeline-rejected-issues"

    @property
    def rate_limit_file(self) -> Path:
        """État anti-boucle des remises en file pour limite de débit (lot 37) :
        compteur + horodatage par issue, purge au-delà de la fenêtre."""
        return self.state_root / ".pipeline-rate-limit.json"

    @property
    def secret_allowlist_file(self) -> Path:
        """Liste blanche LOCALE de secrets (lot 37, optionnelle) : un RuleID gitleaks
        par ligne ; les constats correspondants sont tolérés sur CE déploiement
        seulement. Absent ou vide : aucun constat toléré."""
        return self.state_root / ".pipeline-secret-allowlist"

    @property
    def scan_exceptions_file(self) -> Path:
        """Exceptions de scan explicites (lot 86, SEC-03, optionnelles) : chemins
        publiés (un par ligne, tel que cités par les notes du scan) dont le
        NON-scan (> 8 Mo, gitlink, illisible) est toléré sur CE déploiement par
        l'OPÉRATEUR. Absent : tout fichier publié non scanné bloque la publication
        (le doute bloque)."""
        return self.state_root / ".pipeline-scan-exceptions"

    @property
    def history_file(self) -> Path:
        return self.state_root / ".pipeline-history.jsonl"

    @property
    def run_state_file(self) -> Path:
        """État durable du run courant (lot 41) : phases confirmées, écrit ATOMIQUEMENT
        pendant le run, supprimé à la fin propre. Présent au démarrage = run précédent
        tué ; le run suivant l'archive dans l'historique (outcome « interrupted »)."""
        return self.state_root / ".pipeline-run-state.json"

    def issue_url(self, iid: int) -> str:
        """Lien (markdown) vers l'issue source, selon le tracker."""
        if self.issue_tracker == "jira":
            return f"{self.jira_url.rstrip('/')}/browse/{self.jira_project}-{iid}"
        if self.issue_tracker == "github":
            return f"https://github.com/{self.github_issues_repo}/issues/{iid}"
        if self.issue_tracker == "linear":
            return f"https://linear.app/issue/{self.linear_team_key}-{iid}"
        if self.issue_tracker == "azure_boards":
            from urllib.parse import quote
            return (f"https://dev.azure.com/{quote(self.azure_organization)}/{quote(self.azure_project)}"
                    f"/_workitems/edit/{iid}")
        if self.issue_tracker == "trello":
            return f"https://trello.com/c/{iid:024x}"
        if self.issue_tracker == "asana":
            return f"https://app.asana.com/0/{self.asana_project_gid}/{iid}"
        if self.issue_tracker == "clickup":
            from .task_trackers import ClickUpTracker
            return f"https://app.clickup.com/t/{ClickUpTracker._number(iid)}"
        return f"{self.gitlab_base_url}/{self.tasks_project}/-/issues/{iid}"

    @property
    def needs_gitlab(self) -> bool:
        """GitLab n'est utilisé que si les issues y sont ou si au moins un repo de code n'est pas sur GitHub : sinon
        (issues sur GitHub ou Jira, tous les repos dans GITHUB_REPOS) GITLAB_TOKEN n'est pas exigé."""
        return self.issue_tracker == "gitlab" or any(
            not (self.is_github(r) or self.is_bitbucket(r) or self.is_gitea(r) or self.is_azure(r))
            for r in self.repo_names()
        )

    def is_github(self, name: str) -> bool:
        return name in self.github_repos

    def github_project(self, name: str) -> str:
        """« propriétaire/repo » GitHub d'un repo déclaré dans GITHUB_REPOS."""
        return f"{self.github_owner or self.namespace}/{name}"

    def github_project_map(self) -> dict[str, str]:
        """« namespace/repo » (clé interne du pipeline) -> « propriétaire/repo » GitHub."""
        return {f"{self.namespace}/{name}": self.github_project(name) for name in self.github_repos}

    def is_bitbucket(self, name: str) -> bool:
        return name in self.bitbucket_repos

    def bitbucket_project(self, name: str) -> str:
        """« workspace/repo » du dépôt Bitbucket Cloud."""
        return f"{self.bitbucket_workspace}/{name}"

    def bitbucket_project_map(self) -> dict[str, str]:
        return {f"{self.namespace}/{name}": self.bitbucket_project(name) for name in self.bitbucket_repos}

    def is_gitea(self, name: str) -> bool:
        return name in self.gitea_repos

    def gitea_project(self, name: str) -> str:
        return f"{self.gitea_owner}/{name}"

    def gitea_project_map(self) -> dict[str, str]:
        return {f"{self.namespace}/{name}": self.gitea_project(name) for name in self.gitea_repos}

    def is_azure(self, name: str) -> bool:
        return name in self.azure_repos

    def azure_project_map(self) -> dict[str, str]:
        return {f"{self.namespace}/{name}": name for name in self.azure_repos}

    def code_remote(self, name: str) -> tuple[str, str, str]:
        """(namespace, token, URL HTTPS sans identifiants) pour la forge du dépôt."""
        if self.is_gitea(name):
            return (self.gitea_owner, self.gitea_token, self.gitea_url)
        if self.is_azure(name):
            return (f"{self.azure_organization}/{self.azure_project}/_git", self.azure_token,
                    "https://dev.azure.com")
        if self.is_bitbucket(name):
            return (self.bitbucket_workspace, self.bitbucket_token, "https://bitbucket.org")
        if self.is_github(name):
            return (self.github_owner or self.namespace, self.github_token, "https://github.com")
        return (self.namespace, self.gitlab_token, self.gitlab_base_url)

    def repo_names(self) -> list[str]:
        return [r.name for r in self.repos]

    def repo_type(self, name: str) -> str | None:
        for r in self.repos:
            if r.name == name:
                return r.type
        return None

    def target_branch(self, name: str) -> str:
        """Branche de base du repo : celle de GITLAB_REPOS si précisée, sinon default_branch."""
        for r in self.repos:
            if r.name == name and r.branch:
                return r.branch
        return self.default_branch
