"""
Intégration ECC (github.com/affaan-m/ECC) — couche ADDITIVE au-dessus du
pipeline existant, désactivée par défaut (ECC_ENABLED=false).

Ce qui est branché (chaque capacité s'active séparément) :

1. Profil de hooks : `ECC_HOOK_PROFILE` (minimal | standard | strict) est
   transmis à `opencode` — variable d'environnement réelle d'ECC. Les hooks
   d'ECC ne s'activent que si ECC est installé avec ses hooks (--enable-hooks).
   Attention : GateGuard (filtre des commandes shell destructives) n'existe que
   pour Claude Code ; le plugin OpenCode d'ECC 2.2.3 ne l'embarque pas
   (vérifié par --check-config).
2. Directives de cadrage : plan puis TDD, préfixées au prompt des tâches.
3. Relecture de code : commande ECC `code-review` (`opencode run --command`), informative.
4. Revue de sécurité : commande ECC `security` (agent security-reviewer), informative ;
   blocante en option.
5. Message de commit au format Conventional Commits (convention d'ECC).

Les points 3 à 5 lancent l'IA APRÈS les tests, sur du code déjà testé. Elles
sont donc strictement encadrées par un garde-fou : l'état du dépôt (contenu des
fichiers, HEAD, branche) est figé avant, comparé après, et toute modification
est ANNULÉE — du code modifié par ces appels n'a pas été testé et ne doit
jamais être commité. Si l'annulation échoue, l'appelant ne doit pas commiter.

Pourquoi ne pas simplement lancer `/prp-commit` : cette commande ECC réalise le
commit elle-même, alors que le commit est piloté par le pipeline (tests,
push, MR). On reprend donc sa convention (Conventional Commits) dans un prompt
en lecture seule.

AgentShield (`agentshield scan`) audite la CONFIGURATION d'agent de chaque repo
avant l'IA de tâche : voir agentshield.py. /build-fix : voir build_fix_command(),
utilisée par l'auto-correction des repos node/angular. La mémoire d'ECC
fonctionne par ses hooks, il n'y a rien à appeler ici.

ECC doit être installé dans la config opencode du conteneur (README, section
« Intégration ECC ») pour que les commandes /plan, /tdd, /code-review, /security
et le skill tdd-workflow existent. Sans lui, les directives restent de simples
consignes ; la relecture et la revue de sécurité, elles, sont de vraies invocations
`opencode run --command` qui échouent sans ECC (note « n'a pas abouti », rien n'est bloqué) :
mettre alors ECC_INVOKE_COMMANDS=false pour revenir à des relectures « maison » de l'IA : rien ne casse.

Tous les appels à l'IA passent par opencode_runner.run_task() : sanitize_prompt(),
timeout, retry léger et environnement sans secrets (hardening.untrusted_env).
Aucune fonction de ce module ne lève d'exception en fonctionnement normal : un
échec côté ECC se traduit par un repli loggué, jamais par un crash du pipeline.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from . import budgets, devmode
from .config import Config
from .git_ops import (
    GitCommandError,
    UnsafeGitConfig,
    assert_safe_git_config,
    redact_text,
)
from .git_ops import run as run_cmd
from .hardening import untrusted_env
from .opencode_runner import run_task
from .prompt_rules import PATH_RULE
from .run_logs import allocate_log

logger = logging.getLogger(__name__)

# Valeurs acceptées par ECC_HOOK_PROFILE côté ECC.
VALID_HOOK_PROFILES = ("minimal", "standard", "strict")

# Commandes ECC pour OpenCode (déclarées dans .opencode/opencode.json d'ECC) :
# `security` -> agent security-reviewer, `code-review` -> agent code-reviewer.
# NB : `security-scan` existe aussi, mais c'est AgentShield (audit de la CONFIG de l'agent :
# permissions, hooks, MCP), pas une revue du code — ce n'est pas la bonne commande ici.
ECC_SECURITY_COMMAND = "security"
ECC_REVIEW_COMMAND = "code-review"
ECC_PLAN_COMMAND = "plan"
ECC_TDD_COMMAND = "tdd"
# /build-fix (agent build-error-resolver) est orienté TypeScript (`tsc --noEmit`).
ECC_BUILD_FIX_COMMAND = "build-fix"
BUILD_FIX_REPO_TYPES = ("node", "angular")

_NO_MODIFICATION = (
    "N'ÉDITE, ne CRÉE et ne SUPPRIME AUCUN fichier, et ne lance aucune commande qui modifie le dépôt "
    "(pas de git add, git commit, git reset, git checkout...)"
)

# Le garde-fou (_take_snapshot) et has_changes() font `git add -A` AVANT ces appels : tout est
# indexé, donc un `git diff` sans --cached est VIDE. Ne jamais revenir à un simple `git diff`.
_STAGED_DIFF = (
    "utilise `git diff --cached` et `git status` — les modifications sont déjà indexées, "
    "un `git diff` sans `--cached` serait vide"
)

REVIEW_PROMPT = (
    "Fais une relecture de code EN LECTURE SEULE des modifications en cours dans ce dépôt "
    f"({_STAGED_DIFF}). Applique ECC /code-review si disponible. Signale les régressions, "
    "bugs, oublis, incohérences et tests manquants, par ordre de gravité. Ne rends PASS que "
    "si aucun défaut bloquant ou élevé n'est identifié. Termine par exactement une ligne : "
    "`VERDICT: PASS` (aucun défaut bloquant/élevé) ou `VERDICT: FAIL` (au moins un défaut "
    "bloquant/élevé). "
    f"{_NO_MODIFICATION} : réponds uniquement par ton compte rendu. {PATH_RULE}"
)

SECURITY_PROMPT = (
    "Fais une revue de SÉCURITÉ EN LECTURE SEULE des modifications en cours dans ce dépôt "
    f"({_STAGED_DIFF}) : injections, secrets en clair, dépendances douteuses, "
    "désérialisation, contrôle d'accès, validation des entrées (OWASP Top 10). Si la commande ECC "
    "/security ou l'agent security-reviewer est disponible, applique-le. "
    f"{_NO_MODIFICATION} : réponds uniquement par ton compte rendu. "
    f"{PATH_RULE} "
    "Termine ta réponse par exactement UNE ligne : `VERDICT: PASS` (aucun problème critique ou élevé) "
    "ou `VERDICT: FAIL` (au moins un problème critique ou élevé)."
)

COMMIT_PROMPT = (
    f"Rédige le message de commit des modifications en cours ({_STAGED_DIFF}), au "
    "format Conventional Commits : `type(portée): résumé` à l'impératif, sur UNE seule ligne de 72 "
    "caractères maximum. Réponds UNIQUEMENT par cette ligne : ni markdown, ni guillemets, ni explication. "
    f"{_NO_MODIFICATION} : le commit est fait par le pipeline."
)

# Ligne de verdict tolérante au Markdown que les modèles ajoutent (`**VERDICT: FAIL**`, `VERDICT: PASS`,
# « ## VERDICT: PASS ») et à un court commentaire final entre parenthèses ou après un tiret. Le mot doit
# rester en DÉBUT de ligne (une phrase « je conclus VERDICT: FAIL parce que… » ne compte pas), et le
# commentaire ne doit pas contenir « VERDICT » : la consigne recopiée telle quelle
# (« `VERDICT: PASS` (…) ou `VERDICT: FAIL` (…) ») ne vaut donc jamais verdict.
_VERDICT_RE = re.compile(
    r"^[ \t>#*_`-]*VERDICT[ \t]*:[ \t*_`]*(PASS|FAIL)\b[ \t*_`.]*"
    r"(?:[(\[\u2014\u2013-](?:(?!VERDICT).)*)?$",
    re.IGNORECASE | re.MULTILINE,
)
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CONVENTIONAL_RE = re.compile(
    r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([^()\r\n]+\))?!?: \S.*$"
)
_MAX_COMMIT_LINE = 100


# ---------------------------------------------------------------------------
# Directives et environnement (points 1 et 2)
# ---------------------------------------------------------------------------

def opencode_env(config: Config) -> dict[str, str]:
    """Variables d'environnement ECC à transmettre à `opencode` ({} si désactivé
    ou si le profil n'est pas une valeur reconnue par ECC)."""
    if not config.ecc_enabled:
        return {}
    profile = config.ecc_hook_profile.strip().lower()
    if profile not in VALID_HOOK_PROFILES:
        logger.warning(
            "[ECC] ECC_HOOK_PROFILE=%r invalide (valeurs d'ECC : %s) — profil non transmis",
            config.ecc_hook_profile, ", ".join(VALID_HOOK_PROFILES),
        )
        return {}
    return {"ECC_HOOK_PROFILE": profile}


def run_task_kwargs(config: Config) -> dict[str, Any]:
    """Arguments supplémentaires pour opencode_runner.run_task() : vide quand ECC est
    désactivé, de sorte que le comportement par défaut reste strictement inchangé."""
    env = opencode_env(config)
    return {"extra_env": env} if env else {}


# Les étapes de conception (plan ECC, plan de secours, relectures et révisions)
# doivent toutes être réellement en lecture seule. ECC 2.2.3 fournit une commande
# `/plan` interactive (elle attend une confirmation utilisateur) : en mode pipeline,
# on remplace TEMPORAIREMENT son template par un template non interactif qui garde
# l'agent ECC `planner`, réutilise les arguments du pipeline et émet PLAN_DEBUT/FIN.
# `subtask=false` exécute directement l'agent planner sans délégation Task ; aucun
# accès shell, écriture, édition ni accès aux secrets n'est accordé.
_DESIGN_READONLY_AGENT = {
    # Compatibilité avec le champ historique `tools` d'OpenCode/ECC.
    "tools": {
        "read": True,
        "list": True,
        "glob": True,
        "grep": True,
        "bash": False,
        "write": False,
        "edit": False,
        "task": False,
    },
    # Politique OpenCode : refus EXPLICITE des outils d'écriture et d'exécution, autorisation de
    # ceux de lecture. Pas de joker `"*": "deny"` : mesuré (bissection du 11/11, opencode 1.18.34,
    # modèle beam-free), il bloque `/plan` ~600 s alors que sans lui la passe termine en ~40 s.
    "permission": {
        "bash": "deny",
        "edit": "deny",
        "webfetch": "deny",
        "websearch": "deny",
        "read": {
            "*": "allow",
            "*.env": "deny",
            "*.env.*": "deny",
            "*.env.example": "allow",
        },
        "list": "allow",
        "glob": "allow",
        "grep": "allow",
        "lsp": "allow",
        "external_directory": "deny",
        "task": "deny",
    },
}

_DESIGN_PLAN_COMMAND = {
    "description": "Plan de conception non interactif et en lecture seule pour le pipeline",
    "template": (
        "Tu es le planificateur ECC du pipeline. La commande est exécutée sans interface utilisateur : "
        "ne demande jamais de confirmation, ne pose aucune question et n'attends aucune réponse. "
        "Analyse les exigences et le dépôt, puis retourne immédiatement un plan concis et exploitable. "
        "N'écris aucun code et ne modifie aucun fichier.\n\n"
        "$ARGUMENTS\n\n"
        "Règles de sortie obligatoires : réponds directement, sans attendre une validation utilisateur. "
        "Termine par une ligne PLAN_DEBUT, le corps du plan (60 lignes maximum), puis une ligne PLAN_FIN. "
        "N'ajoute aucun texte après PLAN_FIN. Le format doit être compatible avec le parseur du pipeline."
    ),
    "agent": "planner",
    # Le /plan ECC livré avec ECC 2.2.3 est déclaré subtask:true et attend une
    # confirmation. On exécute ici le même agent directement, sans Task ni attente.
    "subtask": False,
}

_DESIGN_READONLY_CONFIG = {
    # Défense globale sur l'appel de conception : aucun shell, écriture, édition,
    # délégation libre ou accès à un répertoire externe.
    "permission": {
        "bash": "deny",
        "edit": "deny",
        "task": "deny",
        "external_directory": "deny",
        "read": {
            "*": "allow",
            "*.env": "deny",
            "*.env.*": "deny",
            "*.env.example": "allow",
        },
        "list": "allow",
        "glob": "allow",
        "grep": "allow",
        "lsp": "allow",
    },
    "agent": {
        "planner": _DESIGN_READONLY_AGENT,
        # Plan ordinaire, reviewers et révisions sans commande ECC utilisent
        # l'agent principal `build` : ils reçoivent les mêmes restrictions.
        "build": _DESIGN_READONLY_AGENT,
    },
    # Surcharge runtime de /plan : ne touche pas aux fichiers ECC installés.
    "command": {"plan": _DESIGN_PLAN_COMMAND},
}

DESIGN_READONLY_ENV = "PIPELINE_DESIGN_READONLY"


def design_task_kwargs(config: Config) -> dict[str, Any]:
    """Permissions et surveillance adaptées à TOUT appel de revue de conception.

    Le marqueur est consommé côté service agent : il désactive uniquement la
    garde d'inactivité basée sur les changements Git (un plan ne doit rien écrire).
    Le timeout absolu de la commande reste actif. L'overlay verrouille planner et
    build, et ne concerne ni TDD ni les autres appels OpenCode.
    """
    kwargs = run_task_kwargs(config)
    extra_env = dict(kwargs.get("extra_env", {}))
    extra_env[DESIGN_READONLY_ENV] = "true"
    kwargs["extra_env"] = extra_env
    kwargs["config_overlay"] = _DESIGN_READONLY_CONFIG
    return kwargs


def plan_task_kwargs(config: Config) -> dict[str, Any]:
    """Alias historique conservé pour les appelants/testeurs existants."""
    return design_task_kwargs(config)


# ---------------------------------------------------------------------------
# Modèles IA par action (lot 31) : sécurité, relecture, message de commit, /build-fix
# ---------------------------------------------------------------------------

# Modèle de repli HISTORIQUE de chaque action ECC : les trois appels « secondaires »
# passaient par model_dev comme la tâche elle-même, /build-fix participe à la boucle
# d'auto-correction (model_fix, voir pipeline._test_with_autocorrect).
_ECC_MODEL_FALLBACK = {
    "security": "model_dev",     # revue de sécurité /security (agent security-reviewer)
    "review": "model_dev",       # relecture /code-review (agent code-reviewer)
    "commit_msg": "model_dev",   # message de commit Conventional Commits
    "build_fix": "model_fix",    # /build-fix dans l'auto-correction des tests
}
_ECC_MODEL_FIELDS = {
    "security": "ecc_model_security",
    "review": "ecc_model_review",
    "commit_msg": "ecc_model_commit_message",
    "build_fix": "ecc_model_build_fix",
}
ECC_MODEL_ACTIONS = tuple(_ECC_MODEL_FALLBACK)


def ecc_model_for(config: Config, action: str) -> str:
    """Modèle IA d'une action ECC (lot 31) — security, review, commit_msg, build_fix.

    Priorité : variable dédiée de l'action (ECC_MODEL_SECURITY, ECC_MODEL_REVIEW,
    ECC_MODEL_COMMIT_MESSAGE, ECC_MODEL_BUILD_FIX), puis ECC_MODEL (toutes les
    actions), puis le modèle historique de l'action (model_dev, ou model_fix
    pour build_fix). Aucune de ces variables n'est posée par défaut : le
    comportement ne change que pour les actions explicitement redéfinies."""
    if action not in _ECC_MODEL_FALLBACK:
        raise ValueError(
            f"action ECC inconnue {action!r} (actions : {', '.join(ECC_MODEL_ACTIONS)})"
        )
    dedicated = cast("str | None", getattr(config, _ECC_MODEL_FIELDS[action], None))
    if dedicated and dedicated.strip():
        return dedicated.strip()
    if config.ecc_model and config.ecc_model.strip():
        return config.ecc_model.strip()
    return cast(str, getattr(config, _ECC_MODEL_FALLBACK[action]))


def build_fix_command(config: Config, repo_type: str | None) -> str | None:
    """Commande ECC à invoquer pour une tentative d'auto-correction, ou None (prompt maison).
    /build-fix est orienté TypeScript (`tsc --noEmit`) : réservé aux repos node/angular."""
    if not (config.ecc_enabled and config.ecc_build_fix_enabled and config.ecc_invoke_commands):
        return None
    return ECC_BUILD_FIX_COMMAND if repo_type in BUILD_FIX_REPO_TYPES else None


def augment_prompt_with_ecc(prompt: str, config: Config) -> str:
    """Préfixe le prompt de tâche avec les directives de cadrage/TDD activées.
    Ne fait qu'assembler du texte : le résultat repasse de toute façon par
    sanitize_prompt() dans run_task(). Les directives viennent de la config,
    jamais du contenu de l'issue."""
    if not config.ecc_enabled:
        return prompt

    directives = []
    if config.ecc_use_plan_skill:
        directives.append(
            "Avant de coder, établis un plan d'implémentation "
            "(si la commande ECC /plan est disponible, utilise-la)."
        )
    if config.ecc_use_tdd_workflow:
        directives.append(
            "Applique STRICTEMENT le workflow TDD (skill ECC 'tdd-workflow' s'il est disponible) : "
            "1) explore les tests et conventions existants ; 2) AJOUTE un NOUVEAU test ciblé (ne modifie jamais un test existant) AVANT "
            "toute modification du code applicatif ; 3) exécute ce test et constate son échec (RED) ; "
            "4) implémente le minimum nécessaire (GREEN) ; 5) refactorise sans changer le comportement ; "
            "6) relance les tests ciblés puis toute la suite. Ne prétends jamais avoir observé RED si le "
            "test n'a pas réellement été exécuté. Dans le rapport final, indique les commandes exécutées "
            "et leurs codes de sortie."
        )
    if not directives:
        return prompt

    devmode.log_step("Directives ECC préfixées au prompt de la tâche : %s", " | ".join(directives), log=logger)
    return "\n".join(directives) + "\n\n" + prompt


# ---------------------------------------------------------------------------
# Garde-fou : un appel IA « en lecture seule » ne doit rien laisser derrière lui
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Snapshot:
    tree: str          # hash d'arbre git de l'état exact du dossier de travail (non suivis inclus)
    head: str          # commit courant
    ref: str | None    # branche courante (None si HEAD détaché)


def _take_snapshot(repo_dir: Path) -> _Snapshot | None:
    """Photo de l'état exact du dépôt, ou None si git n'a pas pu la prendre.
    `git add -A` est sans conséquence : le commit du pipeline le refait de toute façon.

    Lot 74 : `git add -A` exécute les filtres clean, et cette photo est reprise
    APRÈS chaque appel IA (relecture N-1 pour la photo de la N) — un filtre posé
    dans .git/config par un appel précédent est REFUSÉ avant (photo impossible →
    appel ECC ignoré, sémantique « impossible de figer l'état »), et l'ajout
    reçoit un environnement sans secrets (défense en profondeur)."""
    head = run_cmd(["git", "rev-parse", "HEAD"], cwd=repo_dir, may_fail=True)
    if not head.ok or not head.stdout.strip():
        return None
    try:
        assert_safe_git_config(repo_dir)   # lot 74 : git add exécute les filtres clean
    except (GitCommandError, UnsafeGitConfig) as exc:
        logger.warning("[ECC] %s : photo refusée — %s", repo_dir.name, redact_text(str(exc))[-200:])
        return None
    if not run_cmd(["git", "add", "-A"], cwd=repo_dir, may_fail=True, env=untrusted_env()).ok:
        return None
    tree = run_cmd(["git", "write-tree"], cwd=repo_dir, may_fail=True)
    if not tree.ok or not tree.stdout.strip():
        return None
    ref = run_cmd(["git", "symbolic-ref", "-q", "--short", "HEAD"], cwd=repo_dir, may_fail=True)
    return _Snapshot(tree=tree.stdout.strip(), head=head.stdout.strip(), ref=ref.stdout.strip() or None)


def _restore(repo_dir: Path, snap: _Snapshot) -> None:
    """Remet branche, HEAD, index ET fichiers exactement dans l'état de la photo
    (supprime aussi les fichiers créés depuis, défait un commit parasite).

    Lot 74 : `checkout -f` et `read-tree --reset -u` matérialisent des fichiers
    — ils appliquent les filtres smudge d'une config posée par l'appel IA qui
    vient de tourner. Garde AVANT (refus → aucune commande lancée ; l'appelant
    conclut tree_clean=False et ne commit pas — échec fermé existant) et
    environnement sans secrets (défense en profondeur)."""
    try:
        assert_safe_git_config(repo_dir)   # lot 74 : checkout/read-tree appliquent les filtres smudge
    except (GitCommandError, UnsafeGitConfig) as exc:
        logger.error("[ECC] %s : restauration refusée — %s", repo_dir.name, redact_text(str(exc))[-200:])
        return
    env = untrusted_env()   # lot 74 : aucun secret du pipeline visible d'un éventuel filtre
    current_ref = run_cmd(["git", "symbolic-ref", "-q", "--short", "HEAD"], cwd=repo_dir, may_fail=True)
    if snap.ref and current_ref.stdout.strip() != snap.ref:
        run_cmd(["git", "checkout", "-q", "-f", snap.ref], cwd=repo_dir, may_fail=True, env=env)
    run_cmd(["git", "reset", "--soft", snap.head], cwd=repo_dir, may_fail=True, env=env)
    run_cmd(["git", "read-tree", "--reset", "-u", snap.tree], cwd=repo_dir, may_fail=True, env=env)


@dataclass
class _GuardedRun:
    exit_code: int
    output: str
    reverted: bool     # l'appel a modifié le dépôt : ses modifications ont été annulées
    tree_clean: bool   # le dépôt est revenu EXACTEMENT à son état d'avant l'appel


def _guarded_ai_call(
    repo_dir: Path, config: Config, log_dir: Path, prompt: str, log_name: str,
    command: str | None = None, model: str | None = None,
) -> _GuardedRun | None:
    """Lance l'IA avec `prompt` et garantit qu'elle n'a rien laissé de modifié.
    None si la photo de l'état n'a pas pu être prise : sans elle on ne pourrait pas
    défaire une modification, donc on ne lance pas l'IA du tout.

    model : modèle dédié de l'action (lot 31) ; None = model_dev, comme avant."""
    before = _take_snapshot(repo_dir)
    if before is None:
        logger.warning("[ECC] %s ignoré sur %s : impossible de figer l'état du dépôt", log_name, repo_dir.name)
        return None

    kwargs = run_task_kwargs(config)
    if command and config.ecc_invoke_commands:
        kwargs["command"] = command   # vraie commande ECC ; le prompt devient ses arguments
    # Lot 43 : la consommation des appels secondaires est consignée comme les
    # autres (action = nom du log : security / review / commit_msg).
    action = log_name if log_name in (budgets.ACTION_SECURITY, budgets.ACTION_REVIEW,
                                      budgets.ACTION_COMMIT_MSG) else "ecc"
    model_used = model or config.model_dev
    started_at = budgets.now()
    exit_code, output = run_task(
        repo_dir, prompt, model_used, config.ecc_secondary_timeout_sec,
        allocate_log(log_dir, f"ecc_{log_name}_{repo_dir.name}", repo=repo_dir.name, phase="ecc-" + log_name),
        **kwargs,
    )
    budgets.record_ai_call(action, model_used, budgets.now() - started_at, exit_code, repo=repo_dir.name)

    reverted = False
    tree_clean = True
    if _take_snapshot(repo_dir) != before:
        # Censé être en lecture seule, et pourtant le dépôt a bougé (même si l'appel a ensuite
        # échoué ou expiré) : ces changements n'ont pas été testés.
        reverted = True
        logger.warning("[ECC] %s a modifié %s — annulation de ses modifications", log_name, repo_dir.name)
        _restore(repo_dir, before)
        tree_clean = _take_snapshot(repo_dir) == before
        if not tree_clean:
            logger.error("[ECC] Impossible de restaurer %s à son état d'avant %s", repo_dir.name, log_name)
    return _GuardedRun(exit_code, output, reverted, tree_clean)


# ---------------------------------------------------------------------------
# Relecture, revue de sécurité, message de commit (points 3 à 5)
# ---------------------------------------------------------------------------

@dataclass
class EccOutcome:
    notes: list[str] = field(default_factory=list)  # Markdown à poster sur les issues (informatif)
    commit_message: str | None = None               # None = garder le message du pipeline
    blocked: str | None = None                      # raison d'un blocage (revue de sécurité bloquante)
    tree_clean: bool = True                         # False : NE PAS commiter ce dépôt
    # Lot 33 : résultats synthétiques repris dans la description de la MR (le détail
    # complet reste dans `notes`). security_verdict : PASS/FAIL, None si la revue
    # n'a pas tourné ou n'a donné aucun verdict exploitable.
    security_done: bool = False                     # la revue de sécurité a bien été exécutée
    security_verdict: str | None = None             # PASS | FAIL | None (non concluante)
    review_done: bool = False                       # la relecture de code a bien été exécutée
    review_verdict: str | None = None               # PASS | FAIL | None (non concluante)
    # Comptes rendus des revues ayant rendu un VERDICT: FAIL explicite (vides sinon) : ils nourrissent
    # la correction automatique bornée (ECC_REVIEW_FIX_MAX_ATTEMPTS, review_fix.py). Une revue en erreur,
    # expirée ou sans verdict n'est PAS corrigeable : rien à corriger, la tâche reste bloquée.
    security_fail_text: str = ""
    review_fail_text: str = ""
    blocked_by_fail: bool = False                   # le blocage vient d'un VERDICT: FAIL explicite

    @property
    def fixable(self) -> bool:
        return bool(self.blocked and self.blocked_by_fail and (self.security_fail_text or self.review_fail_text))


_EXIT_TIMEOUT = 124
_EXIT_UPSTREAM_AUTH = 75   # code posé par opencode_runner quand la passerelle IA répond « Upstream authentication failed »


def _failure_reason(exit_code: int, timeout_sec: int) -> str:
    """Cause lisible d'un appel IA secondaire en échec, pour la note GitLab."""
    if exit_code == _EXIT_TIMEOUT:
        return f"délai de {timeout_sec}s dépassé"
    if exit_code == _EXIT_UPSTREAM_AUTH:
        return "passerelle IA : authentification amont refusée"
    return f"code de sortie {exit_code}"


def _note(title: str, repo_name: str, run: _GuardedRun, body: str) -> str:
    lines = [f"{title} sur `{repo_name}`"]
    if run.reverted:
        lines.append(
            "⚠️ Cet appel a modifié des fichiers alors qu'il devait rester en lecture seule : "
            "ses modifications ont été annulées."
        )
    lines.append(body)
    return "\n\n".join(lines)


def _parse_verdict(text: str) -> str | None:
    """Verdict `VERDICT: PASS|FAIL` — échec fermé (lot 82, audit IA-08).

    S'il apparaît AU MOINS UNE ligne de verdict valide, un seul `VERDICT: FAIL`
    dans la sortie rend le verdict FAIL : une réponse contradictoire (FAIL puis
    PASS, quel que soit leur ordre) ne peut pas débloquer une publication — le
    « dernier gagne » d'avant acceptait un FAIL explicite suivi d'un PASS.
    PASS n'est retenu que si AUCUN FAIL valide n'apparaît. None : aucun verdict
    exploitable (revue non concluante, gérée par l'appelant)."""
    found = [v.upper() for v in _VERDICT_RE.findall(text)]
    if "FAIL" in found:
        return "FAIL"
    return found[-1] if found else None


def parse_commit_message(output: str) -> str | None:
    """Extrait un message Conventional Commits de la sortie brute d'opencode (qui peut
    contenir du bruit : codes ANSI, traces d'outils). Dernière ligne conforme, ou None."""
    for line in reversed(_ANSI_RE.sub("", output).splitlines()):
        candidate = line.strip().strip("`\"'").strip()
        if candidate and len(candidate) <= _MAX_COMMIT_LINE and _CONVENTIONAL_RE.match(candidate):
            return candidate
    return None


def _apply_security_result(outcome: EccOutcome, run: _GuardedRun | None,
                           config: Config, repo_name: str) -> None:
    """Apply the historical security decision, independently of execution."""
    if run is not None:
        outcome.security_done = True   # la revue a été invoquée, même si elle a échoué
        if run.exit_code != 0:
            outcome.notes.append(_note("🛡️ **Revue de sécurité ECC**", repo_name, run, f"La revue n'a pas abouti ({_failure_reason(run.exit_code, config.ecc_secondary_timeout_sec)} ; voir le log)."))
            if config.ecc_reviews_fail_closed:
                outcome.blocked = "la revue de sécurité ECC n'a pas abouti (mode fail-closed)"
        else:
            verdict = _parse_verdict(run.output)
            outcome.security_verdict = verdict
            text = run.output.strip()[-1500:]
            if verdict is None:
                text += "\n\n(Aucun verdict explicite : revue non concluante.)"
            outcome.notes.append(_note("🛡️ **Revue de sécurité ECC**", repo_name, run, f"```\n{text}\n```"))
            if verdict == "FAIL":
                outcome.security_fail_text = text
            if verdict == "FAIL" and (config.ecc_security_review_blocking or config.ecc_reviews_fail_closed):
                outcome.blocked = "la revue de sécurité ECC a rendu VERDICT: FAIL"
                outcome.blocked_by_fail = True
            elif verdict is None and config.ecc_reviews_fail_closed:
                outcome.blocked = "la revue de sécurité ECC n'a fourni aucun verdict exploitable"
        outcome.tree_clean = run.tree_clean
    elif config.ecc_reviews_fail_closed:
        outcome.blocked = "impossible de figer le dépôt pour exécuter la revue de sécurité ECC"


def _apply_review_result(outcome: EccOutcome, run: _GuardedRun | None,
                         config: Config, repo_name: str) -> None:
    """Apply the historical quality decision, independently of execution."""
    if run is not None:
        outcome.review_done = True   # lot 33 : la relecture a tourné, même si elle a échoué
        if run.exit_code != 0:
            outcome.notes.append(_note("🔍 **Relecture ECC**", repo_name, run, f"La relecture n'a pas abouti ({_failure_reason(run.exit_code, config.ecc_secondary_timeout_sec)} ; voir le log)."))
            if config.ecc_reviews_fail_closed:
                outcome.blocked = "la relecture ECC n'a pas abouti (mode fail-closed)"
        else:
            outcome.review_verdict = _parse_verdict(run.output)
            if outcome.review_verdict == "FAIL":
                outcome.review_fail_text = run.output.strip()[-1500:]
            outcome.notes.append(_note("🔍 **Relecture ECC**", repo_name, run, f"```\n{run.output.strip()[-1500:]}\n```"))
            if config.ecc_reviews_fail_closed and outcome.review_verdict != "PASS":
                outcome.blocked_by_fail = outcome.review_verdict == "FAIL"
                outcome.blocked = ("la relecture ECC a rendu VERDICT: FAIL" if outcome.review_verdict == "FAIL"
                                   else "la relecture ECC n'a fourni aucun verdict exploitable")
        outcome.tree_clean = run.tree_clean
    elif config.ecc_reviews_fail_closed:
        outcome.blocked = "impossible de figer le dépôt pour exécuter la relecture ECC"


def run_ecc_checks(repo_dir: Path, config: Config, log_dir: Path, fallback_message: str) -> EccOutcome | None:
    """Relecture, revue de sécurité et message de commit, à lancer après les tests et
    avant le commit. Retourne None si rien n'est activé.

    En mode historique, les revues restent informatives sauf configuration de blocage.
    Avec ECC_REVIEWS_FAIL_CLOSED=true, toute revue activée doit aboutir et rendre
    VERDICT: PASS ; absence d'appel, erreur, timeout, verdict absent ou FAIL bloque."""
    if not config.ecc_enabled:
        return None
    if not (config.ecc_security_review_enabled or config.ecc_code_review_enabled or config.ecc_commit_message_enabled):
        return None

    repo_name = repo_dir.name
    outcome = EccOutcome()

    if config.ecc_security_review_enabled:
        run = _guarded_ai_call(repo_dir, config, log_dir, SECURITY_PROMPT, "security",
                               command=ECC_SECURITY_COMMAND, model=ecc_model_for(config, "security"))
        _apply_security_result(outcome, run, config, repo_name)
        if not outcome.tree_clean or outcome.blocked:
            return outcome

    if config.ecc_code_review_enabled:
        run = _guarded_ai_call(repo_dir, config, log_dir, REVIEW_PROMPT, "review",
                               command=ECC_REVIEW_COMMAND, model=ecc_model_for(config, "review"))
        _apply_review_result(outcome, run, config, repo_name)
        if not outcome.tree_clean or outcome.blocked:
            return outcome

    if config.ecc_commit_message_enabled:
        run = _guarded_ai_call(repo_dir, config, log_dir, COMMIT_PROMPT, "commit_msg",
                               model=ecc_model_for(config, "commit_msg"))
        if run is not None:
            outcome.tree_clean = run.tree_clean
            message = parse_commit_message(run.output) if run.exit_code == 0 else None
            if message:
                logger.info("[ECC] Message de commit généré : %r", message)
                outcome.commit_message = message
            else:
                logger.warning("[ECC] Message de commit inutilisable (exit_code=%s) — message par défaut conservé", run.exit_code)

    return outcome
