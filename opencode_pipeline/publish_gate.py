"""
Contrôle de publication (lot 40) : barrière de qualité avant le push GitLab.

Le pipeline publie le travail d'un agent IA. Le moyen le plus court de faire
accepter un code non validé est de toucher à ce qui valide : tests, config de
test, scripts de validation, workflow CI — ou de modifier le dépôt entre la fin
des tests et le push. Deux mécanismes complémentaires, branchés dans
_test_commit_push juste avant commit_and_push() :

1. POLITIQUE DE CONTENU (PUBLISH_TEST_CHANGE_MODE) — le diff qui va être publié
   (arbre de départ de la branche → arbre final indexé) est classé par catégorie :
   code applicatif, tests, configuration de test, scripts de validation, CI,
   dépendances, fichiers sensibles, chemins inhabituels. En mode « additions »
   (défaut, lot 60) : dans un fichier de test EXISTANT, les AJOUTS PURS (aucune
   ligne existante retirée, réordonnée ou modifiée) sont signalés sans blocage —
   modifier ou supprimer une ligne existante (M avec retrait, D, T) BLOQUE, comme
   toucher une configuration de test, un script de validation ou un workflow CI
   (quel que soit le statut). En mode « block » (strict, comportement du lot 40) :
   toucher un test existant bloque, simples ajouts compris. L'ajout d'un NOUVEAU
   fichier de test reste non bloquant (signalé) dans tous les modes, sauf s'il
   introduit des marqueurs de désactivation (skip/only/xfail...). Les exceptions
   sont explicites et traçables : PUBLISH_TEST_CHANGE_ALLOWED_PATHS (globs
   fnmatch, l'étoile traverse les dossiers) ou mode « allow » (comportement
   historique : signal sans blocage). Les catégories « sensible » et « chemin
   inhabituel » ne sont JAMAIS neutralisées par une exception. La détection
   existante de l'auto-correction (autocorrect_guard) alimente aussi la décision :
   un fichier de test modifié par l'IA de correction bloque en modes block et
   additions, même s'il n'apparaît qu'en ajout dans le diff global. Lot 61 : le
   filet couvre en plus les instantanés (`__snapshots__/`, `*.snap`),
   tests.py/test.py, `testing/`, IT*.java/*ITCase.java, cypress/support|plugins,
   phpunit.xml, wdio.conf.*, vitest.workspace.*, un vite.config.* configuré pour
   Vitest, les familles de désactivation unittest/Go/mocha/todo/TestNG/RSpec/QUnit
   (lot 72 : assumeTrue(false), .skipIf, .skip.each — comptage SANS les commentaires :
   un simple commentaire qui mentionne « it.only » ne bloque plus à tort),
   et un `git diff --raw` illisible refuse la publication (échec fermé : un diff
   non classable n'est pas un diff vide). Lot 72 : un fichier de build AJOUTÉ
   (.mvn/maven.config, pom.xml, angular.json) est examiné comme une modification —
   un nouveau `.mvn/maven.config` portant `-DskipTests` est classé config de test
   (bloqué) au lieu de passer pour du code ordinaire. Lot 81 : la CONFIG D'AGENT DU
   DÉPÔT (`AGENTS.md`, `opencode.json`/`opencode.jsonc`, `.mcp.json`, `.opencode/`,
   `.claude/` — le périmètre exact que `agent_rules.md` interdit de modifier) est une
   catégorie propre, bloquée et NON NÉGOCIABLE : ces fichiers pilotent l'agent ou
   déclarent ses outils, les laisser publier revenait à accepter des instructions
   hostiles dans le dépôt cible.

2. EMPREINTE DU CONTENU (PUBLISH_INTEGRITY_CHECK) — au moment de la validation
   (juste avant la publication), l'arbre git indexé est photographié
   (`git write-tree`, même staging que le commit). commit_and_push reçoit
   expected_tree et REFUSE de committer si l'arbre a changé : toute mutation du
   dépôt entre la fin des tests et la publication invalide la validation
   (échec « fermé », rien n'est poussé ; la tâche est à relancer).

   Lot 71 — la chaîne d'empreintes est complète et porte sur les OCTETS :
   - la photo du contenu validé est prise JUSTE AVANT chaque run de tests
     (paramètre validated_tree, capture pilotée par pipeline._test_commit_push) ;
     l'empreinte lot 40 seule, calculée après les tests, ratait un fichier
     modifié pendant leur exécution — désormais l'arbre actuel doit encore
     égaler la photo d'avant tests ;
   - le commit est construit DIRECTEMENT sur l'arbre vérifié (git commit-tree)
     et la branche avancée par update-ref ATOMIQUE (git_ops) : plus de relecture
     d'un index mutable entre la vérification et l'écriture ;
   - core.autocrlf est forcé à false pour toutes les commandes git du pipeline
     (staging = octets bruts) et les blobs indexés sont comparés aux octets des
     fichiers de travail (`git hash-object` avec/sans filtres) : une conversion
     résiduelle (attributs text/eol/ident) ou une dérive post-staging bloque la
     publication (_worktree_byte_mismatches).

Le rapport structuré (JSON : décision, raisons, classification fichier par
fichier, état des contrôles obligatoires) est écrit dans STATE_DIR :
`.pipeline-publish-report-<repo>.json`. Il est toujours recalculé ici — jamais
lu depuis le dépôt cible : un fichier déposé dans le repo par l'agent n'a
aucune influence sur la politique.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .autocorrect_guard import (
    ChangedTestFile,
    config_change_detail,
    config_settings_detail,
    is_test_config_name,
    is_test_path,
    package_json_detail,
    skip_marker_detail,
)
from .config import Config
from .git_ops import (
    GitCommandError,
    UnsafeGitConfig,
    is_unwanted_path,
    redact_text,
    run,
    stage_changes,
    substitution_git_detectee,
)
from .hardening import write_state_file
from .secret_scan import SecretScanOutcome

logger = logging.getLogger(__name__)


# --- catégories de fichiers du diff publié ---------------------------------------------------
CAT_CODE = "code"
CAT_TEST = "test"
CAT_TEST_CONFIG = "config_test"
CAT_CI = "ci"
CAT_VALIDATION = "script_validation"
CAT_DEPENDENCY = "dependance"
CAT_SENSITIVE = "sensible"
CAT_UNUSUAL = "chemin_inhabituel"
# Lot 81 : config d'agent du dépôt (agent_rules.md l'interdit à l'IA ; la barrière
# l'applique techniquement — avant, ces chemins étaient classés « code » et publiés).
CAT_AGENT_CONFIG = "config_agent"

ACTION_ALLOW = "publie"
ACTION_SIGNAL = "signale"
ACTION_BLOCK = "bloque"

# Catégories qu'aucune exception (globs ni mode allow) ne peut neutraliser.
# Lot 81 : la config d'agent rejoint « sensible » et « chemin inhabituel » — des
# instructions hostiles dans AGENTS.md/.opencode/ sont précisément ce qu'une
# exception mal ciblée pourrait laisser passer.
_NON_NEGOTIABLE = frozenset({CAT_SENSITIVE, CAT_UNUSUAL, CAT_AGENT_CONFIG})

_STATUS_LABELS = {"A": "ajouté", "M": "modifié", "D": "supprimé", "T": "type changé"}


# --- détection des chemins -------------------------------------------------------------------
# Workflows CI/CD du repo cible : les modifier peut retirer une validation du pipeline du repo.
_CI_PATH_RE = re.compile(
    r"^(?:\.gitlab-ci\.yml"
    r"|\.gitlab/ci/.+"
    r"|\.github/(?:workflows|actions)/.+"
    r"|\.circleci/.+"
    r"|Jenkinsfile(?:\..+)?|\.jenkinsfile"
    r"|\.drone\.yml|\.woodpecker(?:\..+)?\.ya?ml|\.travis\.yml"
    r"|azure-pipelines(?:\..+)?\.ya?ml|bitbucket-pipelines\.ya?ml"
    # Lot 65 : Google Cloud Build accepte le YAML ET le JSON (cloudbuild.json est
    # la variante officielle équivalente) — la regex ne couvrait que .ya?ml et un
    # cloudbuild.json restait classé « code publié » (NOTE résiduelle des audits
    # post-lot 63/64 : cloudbuild.yaml → ci mais cloudbuild.json → code).
    r"|cloudbuild(?:\..+)?\.(?:ya?ml|json))$"
)
# Scripts et fichiers de validation du repo (hors CI) : orchestrent les contrôles.
_VALIDATION_NAME_RE = re.compile(
    r"^(?:GNUmakefile|makefile|Makefile(?:\.[^.]+)?|justfile|\.justfile|tox\.ini|noxfile\.py"
    r"|gradlew(?:\.bat)?|mvnw(?:\.cmd)?|cakefile|gulpfile(?:\..+)?\.js|Gruntfile(?:\..+)?\.js)$"
)
# Manifestes/lockfiles de dépendances (signalés, non bloquants par défaut).
_DEPENDENCY_NAMES = frozenset({
    "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml",
    "requirements.txt", "requirements-dev.txt", "requirements.lock", "requirements-dev.lock",
    "requirements-audit.txt", "requirements-audit.lock",
    "pyproject.toml", "poetry.lock", "Pipfile", "Pipfile.lock", "setup.py", "setup.cfg",
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
    "gradle.lockfile", "go.mod", "go.sum", "Gemfile", "Gemfile.lock",
    "composer.json", "composer.lock", "renovate.json",
    "pubspec.yaml", "pubspec.lock",   # Flutter / Dart
    "Cargo.toml", "Cargo.lock", "deno.json", "deno.lock",   # lot 61 : Rust/Deno, comme Go/Ruby
})

# Contenu lu pour les détails (marqueurs de skip, script test, réglages sensibles) :
# au-delà, la classification reste valide, seul le détail est absent.
_MAX_DETAIL_BYTES = 1024 * 1024
_MAX_LISTED_FILES = 30

# Lot 61 : vite.config.* sert AUSSI au build (alias, plugins) — la classification en
# config de test dépend donc du CONTENU : un bloc `test` (Vitest embarqué), présent
# côté avant OU après, en fait un mécanisme de validation ; sans bloc des deux côtés
# (build seul, ajout du bloc, retrait du bloc), il reste du code applicatif.
_VITE_CONFIG_RE = re.compile(r"^vite\.config\.[cm]?[jt]s$")
_VITEST_BLOCK_RE = re.compile(r"(?<![\w.$-])test\s*:\s*[{\[\"']")

# Lot 81 : fichiers qui pilotent l'agent dans le dépôt cible. opencode lit
# `AGENTS.md` à la racine ET dans les sous-dossiers (instructions hiérarchiques) —
# le nom est donc protégé à TOUTE profondeur ; `opencode.json(c)` et `.mcp.json`
# portent la config d'exécution et les serveurs MCP ; `.opencode/` et `.claude/`
# contiennent agents, commandes et plugins. Même périmètre que agent_rules.md.
_AGENT_CONFIG_NAMES = frozenset({"AGENTS.md", "opencode.json", "opencode.jsonc", ".mcp.json"})
_AGENT_CONFIG_DIRS = frozenset({".opencode", ".claude"})

# Lot 84 (bloquant sécurité n°1) : la configuration npm/yarn du dépôt pilote CE QUE
# `npm test` exécute vraiment — une `.npmrc` avec `script-shell=/bin/true` fait
# réussir les tests sans les lancer (cas reproduit par l'opérateur). Avant ce lot,
# ces chemins étaient classés « code ordinaire » et publiés. `.yarnrc` comme
# `.yarnrc.yml` (Yarn moderne), à TOUTE profondeur (workspaces npm/yarn lisent un
# .npmrc/.yarnrc par dossier) ; dans le doute, la catégorie stricte est retenue.
_NPM_CONFIG_RE = re.compile(r"^\.(?:npm|yarn)rc(?:\.[^/]*)?$")
_NPM_CONFIG_DETAIL = (
    "configuration npm/yarn — une .npmrc avec `script-shell` (ex. /bin/true) "
    "fait réussir les tests sans les lancer ; `registry`/`proxy` redirigent aussi "
    "les installations"
)


def _est_config_agent(path: str) -> bool:
    """True si le chemin est la config d'agent du dépôt (catégorie non négociable)."""
    if PurePosixPath(path).name in _AGENT_CONFIG_NAMES:
        return True
    premier = PurePosixPath(path).parts[:1]
    return bool(premier) and premier[0] in _AGENT_CONFIG_DIRS


def _has_vitest_block(text: str) -> bool:
    """True si le contenu définit un bloc `test` (Vitest embarqué dans vite.config.*).

    `latest:` ou une URL ne déclenchent pas (lookbehind) ; un commentaire qui en
    contient un oui — faux positif assumé : dans le doute, c'est la catégorie
    stricte qui est retenue, jamais la permissive."""
    return bool(_VITEST_BLOCK_RE.search(text))


def unusual_path_reason(path: str) -> str | None:
    """Raison si le chemin n'est pas un chemin relatif normal (None sinon).

    Chemin absolu, segment « .. », séparateur Windows, espaces en bord, chemin vide :
    git n'en produit normalement pas — s'il y en a un dans le diff, c'est suspect."""
    if not path or path != path.strip() or "\x00" in path or "\\" in path:
        return "chemin vide ou non normalisé"
    if path.startswith("/"):
        return "chemin absolu"
    if ".." in path.split("/"):
        return "segment « .. » présent"
    return None


def _symlink_or_submodule(dst_mode: str) -> str | None:
    if dst_mode == "120000":
        return "lien symbolique"
    if dst_mode == "160000":
        return "sous-module (gitlink)"
    return None


def classify_path(
    path: str, status: str, *, old_text: str = "", new_text: str = "", dst_mode: str = "100644",
) -> tuple[str, str]:
    """Catégorie + détail d'un chemin du diff publié.

    Les contenus (old_text/new_text) alimentent les précisions (marqueurs de
    skip, script « test », réglages sensibles) ; sans eux, la catégorie reste
    correcte, seul le détail peut manquer."""
    name = PurePosixPath(path).name
    unusual = unusual_path_reason(path) or _symlink_or_submodule(dst_mode)
    if unusual:
        return CAT_UNUSUAL, unusual
    # Lot 81 : AVANT la détection des tests — un `opencode.json` ou un `AGENTS.md`
    # sous un dossier de test reste de la config d'agent (la catégorie bloquante
    # prime toujours sur la catégorie signalée).
    if _est_config_agent(path):
        return CAT_AGENT_CONFIG, ""
    # Lot 84 : AVANT la détection des dossiers de test — une `.npmrc` sous `tests/`
    # reste une configuration npm (même catégorie bloquante, détail dédié).
    if _NPM_CONFIG_RE.match(name):
        return CAT_TEST_CONFIG, _NPM_CONFIG_DETAIL
    if is_test_path(path):
        # Les noms de config de test reconnus par autocorrect_guard (pytest.ini,
        # jest.config.*, karma.conf.*, ...) sont des mécanismes de validation.
        if is_test_config_name(name):
            detail = config_settings_detail(old_text, new_text) if status in ("M", "T") else ""
            return CAT_TEST_CONFIG, detail or ""
        if name == "package.json":
            # Lot 61 : package.json DANS un dossier de test — le détail « script test /
            # config Jest » doit survivre à la classification par dossier (sans quoi un
            # ajout pur à la config Jest d'un package.json sous tests/ serait signalé
            # comme un ajout de test au lieu de bloquer).
            detail = package_json_detail(old_text, new_text) or ""
            return (CAT_TEST_CONFIG, detail) if detail else (CAT_TEST, "")
        detail = skip_marker_detail(old_text, new_text) or ""
        return CAT_TEST, detail
    if _VITE_CONFIG_RE.match(name) and (_has_vitest_block(new_text) or _has_vitest_block(old_text)):
        # Lot 61 : vite.config.* configuré pour Vitest — modifier ce fichier, c'est
        # toucher le mécanisme qui choisit les tests lancés (même discipline que
        # pom.xml ; distinguer build/tests dans du TS n'est pas fiable, le bloc
        # `test` suffit à qualifier le fichier — l'ajouter ou le RETIRER compte aussi).
        return CAT_TEST_CONFIG, "configuré pour Vitest (bloc `test`)"
    if _CI_PATH_RE.match(path):
        return CAT_CI, ""
    if name == "package.json":
        detail = package_json_detail(old_text, new_text) or ""
        return (CAT_TEST_CONFIG, detail) if detail else (CAT_DEPENDENCY, "")
    build_detail = config_change_detail(path, old_text, new_text) if status in ("A", "M", "T") else None
    if build_detail:
        # pom.xml/.mvn (skipTests, filtres Surefire) et angular.json (cible test)
        # : toucher un mécanisme de validation du build. Lot 72 : un fichier de
        # build AJOUTÉ est examiné comme une modification — l'ajout d'un nouveau
        # `.mvn/maven.config` portant `-DskipTests` était classé « code ordinaire »
        # (seule la modification d'un fichier existant était repérée) et passait
        # la barrière ; `config_change_detail` compte les drapeaux de `new` au-delà
        # de ceux de `old` (vide pour un ajout), le détail et la catégorie s'appliquent
        # donc au même titre qu'une modification.
        return CAT_TEST_CONFIG, build_detail
    if name in _DEPENDENCY_NAMES or path in _DEPENDENCY_NAMES:
        return CAT_DEPENDENCY, ""
    if _VALIDATION_NAME_RE.match(name) or PurePosixPath(path).parts[:1] == ("scripts",):
        return CAT_VALIDATION, ""
    if is_unwanted_path(path):
        # .env, clés, logs, artefacts de build : ne doivent JAMAIS être publiés
        # (stage_changes n'écarte que les NOUVEAUX fichiers indésirables ; un
        # fichier indésirable déjà suivi et modifié resterait dans le diff).
        return CAT_SENSITIVE, ""
    return CAT_CODE, ""


def _default_action(category: str, status: str, detail: str) -> str:
    if category in (CAT_SENSITIVE, CAT_UNUSUAL, CAT_AGENT_CONFIG,
                    CAT_TEST_CONFIG, CAT_CI, CAT_VALIDATION):
        return ACTION_BLOCK
    if category == CAT_TEST:
        if status in ("M", "D", "T"):
            return ACTION_BLOCK          # toucher un test existant
        return ACTION_BLOCK if detail else ACTION_SIGNAL
        # ajout d'un NOUVEAU fichier de test propre : signalé (légitime quand la
        # tâche consiste à écrire des tests) ; avec marqueurs de skip : bloqué
    if category == CAT_DEPENDENCY:
        return ACTION_SIGNAL
    return ACTION_ALLOW


def _matches_allowed(path: str, globs: Sequence[str]) -> str | None:
    """Glob qui autorise le chemin, None sinon. Un glob finissant par « / » est
    un préfixe de dossier. fnmatch : l'étoile traverse les dossiers."""
    for glob in globs:
        if glob.endswith("/"):
            if path.startswith(glob):
                return glob
        elif fnmatch.fnmatchcase(path, glob):
            return glob
    return None


@dataclass(frozen=True)
class DiffEntry:
    status: str        # lettre git : A, M, D, T
    path: str
    src_mode: str = "100644"
    dst_mode: str = "100644"
    category: str = CAT_CODE
    detail: str = ""
    # Lot 60 (statut M seulement) : True si le nouveau contenu s'obtient en
    # n'AJOUTANT que des lignes (aucune existante retirée, réordonnée ou
    # modifiée) ET si les deux contenus ont été lus intégralement — False sinon
    # (contenu incertain, tronqué ou illisible : le doute bloque).
    additions_only: bool = False
    # Lot 71 : SHA du blob d'ARRIVÉE dans l'index (côté tree publié) — sert à la
    # vérification par octets (fichier de travail == blob indexé). Vide quand
    # l'entrée n'a pas de contenu d'arrivée (suppression) ou est un gitlink.
    dst_sha: str = ""


@dataclass(frozen=True)
class FileVerdict:
    path: str
    status: str
    category: str
    action: str           # publie | signale | bloque
    detail: str = ""
    exception: str = ""   # glob ou « mode allow » si une exception a neutralisé un blocage


@dataclass
class PolicyDecision:
    blocked: bool = False
    reasons: tuple[str, ...] = ()
    files: tuple[FileVerdict, ...] = ()
    exceptions_used: tuple[str, ...] = ()
    mode: str = "block"


def evaluate_policy(
    entries: Sequence[DiffEntry], *, mode: str, allowed_paths: Sequence[str],
) -> PolicyDecision:
    """Décision de la politique de contenu pour un diff déjà classé."""
    files: list[FileVerdict] = []
    reasons: list[str] = []
    exceptions: list[str] = []
    for entry in entries:
        action = _default_action(entry.category, entry.status, entry.detail)
        exception = ""
        if action == ACTION_BLOCK:
            if (mode == "additions" and entry.category == CAT_TEST and entry.status == "M"
                    and entry.additions_only and not entry.detail):
                # Lot 60 : ajouts purs dans un fichier de test existant —
                # signalés, pas bloqués. Un détail (marqueur de skip/only ajouté)
                # maintient le blocage : désactiver un test n'est jamais un
                # « ajout pur ».
                action, exception = ACTION_SIGNAL, "mode additions (ajouts purs)"
            elif mode == "allow" and entry.category not in _NON_NEGOTIABLE:
                action, exception = ACTION_SIGNAL, "mode allow"
            elif matched := _matches_allowed(entry.path, allowed_paths):
                if entry.category not in _NON_NEGOTIABLE:
                    action, exception = ACTION_SIGNAL, matched
        if action == ACTION_BLOCK:
            label = _STATUS_LABELS.get(entry.status, entry.status)
            reason = f"`{entry.path}` ({label}, {entry.category})"
            if entry.detail:
                reason += f" — {entry.detail}"
            reasons.append(reason)
        elif exception:
            exceptions.append(f"{entry.path} → {exception}")
        files.append(FileVerdict(entry.path, entry.status, entry.category, action, entry.detail, exception))
    return PolicyDecision(blocked=bool(reasons), reasons=tuple(reasons), files=tuple(files),
                          exceptions_used=tuple(exceptions), mode=mode)


# --- empreinte du contenu --------------------------------------------------------------------
def staged_tree(repo_dir: Path) -> tuple[str | None, str | None]:
    """(arbre git du contenu indexé, None) ou (None, erreur).

    Même staging que le commit futur (stage_changes) : l'empreinte décrit
    exactement ce qui serait committé. (None, None) si le dossier n'est pas un
    dépôt git : la publication y est de toute façon impossible (commit_and_push
    échouera sur le staging) — le garde-fou est inactif, pas contourné."""
    if not (repo_dir / ".git").exists():
        return None, None
    try:
        stage_changes(repo_dir)
    except (GitCommandError, UnsafeGitConfig) as exc:
        return None, redact_text(str(exc))
    result = run(["git", "write-tree"], cwd=repo_dir, may_fail=True)
    sha = result.stdout.strip()
    if not result.ok or not sha:
        detail = redact_text((result.stderr or result.stdout or "").strip()[-200:])
        return None, f"`git write-tree` a échoué{f' : {detail}' if detail else ''}"
    return sha, None


# --- lot 60 : ajouts purs dans un fichier existant --------------------------------------------
def _pure_additions(old_text: str, new_text: str) -> bool:
    """True si `new_text` s'obtient depuis `old_text` en n'AJOUTANT que des lignes —
    autrement dit si l'ancien contenu, ligne à ligne, est une sous-séquence du
    nouveau (aucune ligne retirée, réordonnée ou modifiée). L'analyse porte sur
    les contenus avant/après déjà lus pour la classification : aucun
    sous-processus supplémentaire, coût O(n+m).

    Cas limite assumé : le retour à la ligne FINAL fait partie du contenu
    (découpage sur « \\n ») — ajouter des lignes à un fichier sans « \\n » final
    reste « ajouts purs », retirer ce « \\n » compte comme une modification
    (bloquée, choix conservateur). Contenu tronqué (_MAX_DETAIL_BYTES) : analyse
    incertaine → False (échec fermé)."""
    if len(old_text) >= _MAX_DETAIL_BYTES or len(new_text) >= _MAX_DETAIL_BYTES:
        return False
    anciennes = old_text.split("\n")
    i = 0
    for ligne in new_text.split("\n"):
        if i < len(anciennes) and ligne == anciennes[i]:
            i += 1
    return i == len(anciennes)


def _diff_entries(repo_dir: Path, base_tree: str, tree: str) -> tuple[DiffEntry, ...] | None:
    """Diff (arbre → arbre) classé, None si le diff est illisible (lot 61 : échec fermé).

    `--raw -z --no-renames` : un renommage de fichier apparaît comme une
    suppression + un ajout, tous deux classés. Un échec du sous-processus OU une
    sortie non comprise (en-tête inattendu) renvoie None : l'appelant refuse la
    publication — un diff non classable ne doit jamais équivaloir à un diff vide
    (le filet serait ouvert sans prévenir).

    Lot 46 : les contenus avant/après nécessaires à la classification (textes des
    fichiers A/M/T) sont lus PAR LOT (`_show_many`) au lieu d'un `git show` par
    côté — mêmes octets, mêmes textes, donc mêmes décisions ; une lecture groupée
    incompréhensible retombe sur `git show` fichier par fichier.

    Lot 60 : chaque entrée M porte en plus `additions_only` (ajouts purs), calculé
    sur ces mêmes contenus — une lecture impossible (None) ne compte JAMAIS comme
    un contenu vide et laisse additions_only à False (le doute bloque)."""
    result = run(
        ["git", "diff", "--raw", "--no-renames", "--no-color", "-z", "--no-abbrev", base_tree, tree],
        cwd=repo_dir, may_fail=True,
    )
    if not result.ok:
        logger.warning("[publication] %s : `git diff --raw` a échoué — diff publié non classable", repo_dir.name)
        return None
    bruts: list[tuple[str, str, str, str, str]] = []   # (src_mode, dst_mode, path, status, dst_sha)
    tokens = result.stdout.split("\0")
    for i in range(0, len(tokens) - 1, 2):
        header, path = tokens[i], tokens[i + 1]
        parts = header[1:].split(" ") if header.startswith(":") else []
        if not path or len(parts) != 5:
            # Lot 61 : sortie non comprise — même traitement qu'un échec : le doute
            # bloque (aucune ligne du diff ne doit pouvoir échapper au classement).
            logger.warning("[publication] %s : sortie `git diff --raw` incomprise — diff non classable", repo_dir.name)
            return None
        src_mode, dst_mode, _src_sha, _dst_sha, status = parts
        bruts.append((src_mode, dst_mode, path, status[0], _dst_sha))
    # Une seule lecture groupée pour tous les contenus utiles à la classification.
    demandes = (
        [(base_tree, p) for _, _, p, s, _ in bruts if s in ("M", "T")]
        + [(tree, p) for _, _, p, s, _ in bruts if s in ("A", "M", "T")]
    )
    contenus = _show_many(repo_dir, demandes)
    entries: list[DiffEntry] = []
    for src_mode, dst_mode, path, status, dst_sha in bruts:
        additions_only = False
        if status not in ("A", "M", "D", "T"):
            category, detail = CAT_UNUSUAL, f"statut git inattendu {status!r}"
        else:
            if contenus is not None:
                lu_old = contenus.get((base_tree, path)) if status in ("M", "T") else ""
                lu_new = contenus.get((tree, path)) if status in ("A", "M", "T") else ""
            else:
                lu_old = _show(repo_dir, base_tree, path) if status in ("M", "T") else ""
                lu_new = _show(repo_dir, tree, path) if status in ("A", "M", "T") else ""
            # None = lecture impossible : la classification garde "" (comportement
            # antérieur), mais additions_only reste False — le doute bloque.
            old_text = lu_old or ""
            new_text = lu_new or ""
            additions_only = bool(status == "M" and lu_old is not None and lu_new is not None
                                  and _pure_additions(old_text, new_text))
            category, detail = classify_path(path, status, old_text=old_text, new_text=new_text, dst_mode=dst_mode)
        entries.append(DiffEntry(status, path, src_mode, dst_mode, category, detail, additions_only, dst_sha))
    return tuple(entries)


# Lot 46 : la classification lit le contenu AVANT et APRÈS de chaque fichier du
# diff. Un `git show` par côté coûtait 2 sous-processus PAR fichier (mesure lot
# 46 : 255 sous-processus et ~0,6 s pour un diff de 200 fichiers). `git
# cat-file --batch -z` lit les mêmes objets par lots de _BATCH_CHUNK : mêmes
# octets, même décodage (errors="replace"), même troncature, donc les mêmes
# décisions — et la mémoire reste bornée (_BATCH_CHUNK contenus simultanés).
_BATCH_CHUNK = 16


def _show_many(
    repo_dir: Path, requests: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], str | None] | None:
    """Contenus (`arbre:chemin`) lus par lots via `git cat-file --batch -z`.

    Retourne None si une réponse n'est pas comprise — l'appelant retombe alors
    sur `git show` fichier par fichier (comportement antérieur, décision
    identique) : la lecture groupée est une optimisation, jamais une source
    d'erreur. Une requête invalide (chemin avec retour à la ligne, par exemple)
    rend donc le lot entier illisible, ce qui ne change aucun verdict.
    Chaque VALEUR est None si l'objet demandé est absent (gitlink, dépôt corrompu)
    : absent n'est pas vide — le mode additions ne doit jamais autoriser sur une
    lecture incertaine (lot 60)."""
    contenus: dict[tuple[str, str], str | None] = {}
    for debut in range(0, len(requests), _BATCH_CHUNK):
        lot = _show_many_chunk(repo_dir, requests[debut:debut + _BATCH_CHUNK])
        if lot is None:
            return None
        contenus.update(lot)
    return contenus


def _show_many_chunk(
    repo_dir: Path, chunk: Sequence[tuple[str, str]],
) -> dict[tuple[str, str], str | None] | None:
    """Un lot de la lecture groupée. Format `cat-file --batch` : l'en-tête
    « <oid> <type> <taille> » donne la taille EN OCTETS du contenu qui suit —
    la lecture se fait donc en bytes, puis chaque contenu est décodé exactement
    comme le ferait le tube en mode texte de `git show` (errors="replace")."""
    if not chunk:
        return {}
    requete = "".join(f"{tree}:{path}\0" for tree, path in chunk)
    result = run(
        ["git", "cat-file", "--batch", "-z"],
        cwd=repo_dir, may_fail=True, input=requete.encode("utf-8"), text=False,
    )
    if not result.ok:
        return None
    raw = result.stdout
    octets = raw if isinstance(raw, bytes) else raw.encode("utf-8", errors="replace")
    lu: dict[tuple[str, str], str | None] = {}
    pos = 0
    try:
        for tree, path in chunk:
            fin_entete = octets.index(b"\n", pos)
            entete = octets[pos:fin_entete]
            if entete.endswith(b" missing"):
                # Objet absent (dont gitlink/sous-module) : comme l'échec de
                # `git show` (fatal: bad object) → None, JAMAIS confondu avec un
                # contenu vide ("" = blob réellement vide, lot 60).
                lu[(tree, path)] = None
                pos = fin_entete + 1
                continue
            morceaux = entete.split(b" ")
            if len(morceaux) != 3 or morceaux[1] != b"blob":
                return None
            taille = int(morceaux[2])
            debut_contenu = fin_entete + 1
            fin_contenu = debut_contenu + taille
            if fin_contenu >= len(octets) or octets[fin_contenu:fin_contenu + 1] != b"\n":
                return None
            lu[(tree, path)] = octets[debut_contenu:fin_contenu].decode("utf-8", errors="replace")[:_MAX_DETAIL_BYTES]
            pos = fin_contenu + 1
    except ValueError:
        return None
    if pos != len(octets):
        return None
    return lu


def _show(repo_dir: Path, tree: str, path: str) -> str | None:
    """Contenu d'un blob (tronqué), ou None si la lecture échoue — un contenu
    absent ne doit jamais pouvoir passer pour un contenu vide (lot 60)."""
    shown = run(["git", "show", f"{tree}:{path}"], cwd=repo_dir, may_fail=True)
    if not shown.ok:
        return None
    return shown.stdout[:_MAX_DETAIL_BYTES]


# --- lot 71 : les octets publiés sont les octets testés --------------------------------------
_GITLINK_MODE = "160000"
_SYMLINK_MODE = "120000"
_ZERO_SHA_RE = re.compile(r"^0+$")
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")   # SHA-1 (40) ou SHA-256 (64)


def _hash_objects(repo_dir: Path, paths: Sequence[str], *, no_filters: bool) -> dict[str, str] | None:
    """SHA de chaque fichier de l'arbre de travail, par lot (`git hash-object
    --stdin-paths`, un chemin par ligne). no_filters=True : les octets BRUTS du
    disque (aucune conversion autocrlf/attributs) ; False : les octets que
    `git add` stockerait (mêmes conversions que le staging). None : échec OU
    sortie non comprise (chemin avec retour à la ligne : le doute bloque,
    échec fermé)."""
    if not paths:
        return {}
    cmd = ["git", "hash-object", "--stdin-paths"]
    if no_filters:
        cmd.append("--no-filters")
    result = run(cmd, cwd=repo_dir, may_fail=True,
                 input=("\n".join(paths) + "\n").encode("utf-8"), text=False)
    if not result.ok:
        return None
    raw = result.stdout
    octets = raw if isinstance(raw, bytes) else str(raw).encode("utf-8", errors="replace")
    shas = _SHA_RE.findall(octets.decode("ascii", errors="replace"))
    if len(shas) != len(paths):
        return None
    # Lot 83 (B905) : strict=True — l'égalité des longueurs vient d'être
    # vérifiée juste au-dessus ; un désaccord futur doit lever, pas tronquer.
    return dict(zip(paths, shas, strict=True))


def _worktree_byte_mismatches(repo_dir: Path, entries: Sequence[DiffEntry]) -> list[str]:
    """Lot 71 : garantit que les OCTETS qui seront publiés (blobs de l'index) sont
    exactement les octets qui ont été testés (fichiers de l'arbre de travail).

    L'empreinte (write-tree) verrouille l'arbre INDEXÉ, mais les tests, eux,
    s'exécutent sur les FICHIERS de l'arbre de travail : une conversion git
    (core.autocrlf, attributs text/eol/ident — un filtre clean est déjà refusé
    par stage_changes) réécrivait les octets au staging, et le push partait avec
    des octets différents de ceux que les tests ont exercés. Pour chaque entrée
    du diff avec un contenu d'arrivée (A/M/T, hors lien symbolique et gitlink) :
    - hash SANS filtres (octets bruts du disque) == blob indexé → parfait ;
    - sinon, hash AVEC filtres == blob indexé → conversion git détectée → bloqué ;
    - sinon → le fichier de travail a changé après le staging (ou est illisible)
      → bloqué.
    Un fichier absent de l'arbre de travail ou des octets incalculables bloquent
    aussi (échec fermé)."""
    candidats = []
    absents: list[str] = []
    for e in entries:
        if e.status not in ("A", "M", "T") or not e.dst_sha or _ZERO_SHA_RE.match(e.dst_sha):
            continue
        if e.dst_mode in (_SYMLINK_MODE, _GITLINK_MODE):
            continue
        if (repo_dir / e.path).is_symlink():
            # Le blob d'un lien symbolique est le texte de la cible ; hash-object
            # lirait le CONTENU de la cible — comparaison sans signe, on ignore.
            continue
        if not (repo_dir / e.path).exists():
            absents.append(e.path)
            continue
        candidats.append(e)
    problemes = [f"`{p}` — fichier absent de l'arbre de travail alors qu'il est indexé : "
                 "les octets testés ne sont plus ceux qui seraient publiés" for p in absents]
    if not candidats:
        return problemes
    chemins = [e.path for e in candidats]
    brut = _hash_objects(repo_dir, chemins, no_filters=True)
    if brut is None:
        return ["octets du contenu publié incalculables (`git hash-object --no-filters` a échoué) — "
                "publication refusée par précaution"]
    filtres = _hash_objects(repo_dir, chemins, no_filters=False)
    if filtres is None:
        return ["octets du contenu publié incalculables (`git hash-object` a échoué) — "
                "publication refusée par précaution"]
    problemes_octets: list[str] = []
    for entry in candidats:
        if (brut.get(entry.path) or "") == entry.dst_sha:
            continue
        if (filtres.get(entry.path) or "") == entry.dst_sha:
            problemes_octets.append(
                f"`{entry.path}` — conversion git active (core.autocrlf ou attributs text/eol/ident) : "
                "les octets publiés (index) diffèrent des octets testés (arbre de travail)"
            )
            continue
        problemes_octets.append(
            f"`{entry.path}` — le fichier de travail ne correspond pas au contenu indexé "
            "(modifié après le staging ?) : les octets testés ne sont plus ceux qui seraient publiés"
        )
    return problemes + problemes_octets


# --- verdict de publication ------------------------------------------------------------------
@dataclass
class PublicationVerdict:
    blocked: bool = False
    reason: str | None = None
    reasons: tuple[str, ...] = ()
    report: dict[str, Any] = field(default_factory=dict)
    report_name: str | None = None
    staged_tree: str | None = None
    # True seulement si le dossier est un dépôt git. False : la publication y est
    # impossible (le commit échouera de lui-même) ; le garde-fou est inactif, pas
    # contourné — un repo traité par le pipeline a toujours été préparé par git.
    active: bool = True


def _scan_status(outcome: SecretScanOutcome | None, enabled: bool) -> str:
    if not enabled or outcome is None:
        return "désactivé"
    if outcome.blocked:
        return "constat bloquant"
    if outcome.scanned:
        return "exécuté (aucun constat)" if not outcome.findings else "constat(s) signalé(s)"
    return "indisponible (non bloquant, choix opérateur)"


def evaluate_publication(
    config: Config,
    repo_dir: Path,
    repo_name: str,
    branch_name: str,
    baseline_tree: str | None,
    *,
    policy_active: bool,
    tests_ok: bool,
    modified_tests: Sequence[ChangedTestFile] = (),
    secrets: SecretScanOutcome | None = None,
    opencode_json: SecretScanOutcome | None = None,
    ecc: Any | None = None,
    validated_tree: str | None = None,
) -> PublicationVerdict:
    """Décision complète de publication pour un repo : politique de contenu +
    contrôles obligatoires + empreinte. Échec fermé : en cas d'incertitude
    (arbre incalculable, état de départ manquant), la publication est refusée.

    policy_active=False (appel direct hors pipeline) : la politique de contenu
    n'est pas évaluée faute de fil d'exécution complet ; l'empreinte, elle,
    reste active dès qu'un dépôt git est présent.

    validated_tree (lot 71) : empreinte du contenu photographié JUSTE AVANT le
    lancement des tests (dernière photo avant le run de tests qui a réussi).
    L'empreinte lot 40 seule était calculée après les tests : un fichier modifié
    pendant leur exécution était indexé, photographié, et publié comme s'il avait
    été validé. Ici, l'arbre actuel doit encore égaler la photo d'avant tests —
    sinon la validation portait sur un autre contenu et la publication est
    refusée. La vérification par octets (_worktree_byte_mismatches) complète :
    les blobs indexés doivent être les octets exacts des fichiers de travail."""
    mode = (config.publish_test_change_mode
            if config.publish_test_change_mode in ("block", "additions", "allow") else "block")
    tree, tree_error = staged_tree(repo_dir)
    verdict = PublicationVerdict(staged_tree=tree, active=(repo_dir / ".git").exists())

    reasons: list[str] = []
    decision = PolicyDecision(mode=mode)
    if not verdict.active:
        # Pas un dépôt git : rien à classer, rien à photographier.
        verdict.report = _build_report(
            repo_name, branch_name, decision, None, None, controles={}, note="dépôt non git, garde-fou inactif",
        )
        verdict.blocked = False
        return verdict

    # Lot 86 (SEC-01) : mécanismes Git de substitution d'objets/aveuglement des
    # lectures (refs/replace/*, .git/info/grafts, .git/info/attributes) — l'agent
    # a accès en écriture à .git/ ; ces mécanismes feraient lire le FAUX aux
    # contrôles (diff, empreintes, extraction du scan) pendant que le push
    # transmet le VRAI. GIT_NO_REPLACE_OBJECTS=1 neutralise déjà la substitution
    # pour toutes les commandes git du pipeline ; l'existence même de ces
    # mécanismes n'a aucun usage légitime ici : chaque mécanisme présent, ou
    # chaque vérification impossible, est une raison (échec fermé).
    raisons_substitution = substitution_git_detectee(repo_dir)
    reasons.extend(raisons_substitution)

    if tree_error is not None:
        reasons.append(f"empreinte du contenu incalculable : {tree_error}")
    elif not config.publish_integrity_check:
        logger.warning("[publication] %s : empreinte désactivée (PUBLISH_INTEGRITY_CHECK=false)", repo_name)
    elif (validated_tree is not None and tree is not None and validated_tree != tree):
        # Lot 71 : la photo d'avant tests ne correspond plus à l'arbre actuel —
        # ce qui va être publié n'est pas ce que les tests ont exercé.
        reasons.append(
            f"contenu modifié depuis le lancement des tests (empreinte avant tests {validated_tree[:12]}, "
            f"actuelle {tree[:12]}) — la validation portait sur un autre contenu, publication refusée"
        )

    if policy_active and baseline_tree is None and tree is not None:
        reasons.append("état de départ indisponible — impossible de classer le diff publié")
    elif policy_active and baseline_tree is not None and tree is not None:
        entries = _diff_entries(repo_dir, baseline_tree, tree)
        if entries is None:
            # Lot 61 : échec fermé — un diff illisible n'est PAS un diff vide ; publier
            # sans classement ouvrirait le filet sans prévenir.
            reasons.append("`git diff --raw` a échoué ou n'a pas été compris — diff publié non classable, "
                           "publication refusée par précaution")
        else:
            decision = evaluate_policy(entries, mode=mode, allowed_paths=config.publish_test_change_allowed_paths)
            reasons.extend(decision.reasons)
            # Lot 71 : les octets des blobs indexés doivent être exactement ceux
            # des fichiers de travail testés (conversions autocrlf/attributs et
            # modifications post-staging bloquées — voir _worktree_byte_mismatches).
            raisons_octets = _worktree_byte_mismatches(repo_dir, entries)
            reasons.extend(raisons_octets)
            # La détection de l'auto-correction alimente la décision : un fichier de
            # test modifié par l'IA de correction bloque, même s'il n'apparaît qu'en
            # ajout dans le diff global (le fichier n'existait pas avant la tâche) —
            # en modes block ET additions : l'entité qui répare ne touche pas à ce
            # qui valide, même en n'ajoutant que des lignes.
            if mode in ("block", "additions"):
                blocked_paths = {f.path for f in decision.files if f.action == ACTION_BLOCK}
                for change in modified_tests:
                    if change.path not in blocked_paths:
                        label = _STATUS_LABELS.get(change.status, change.status)
                        reasons.append(
                            f"`{change.path}` ({label}, test) — modifié par l'IA de correction après les tests initiaux"
                        )

    if not tests_ok:
        reasons.append("les tests obligatoires ne sont pas passés (aucune publication)")

    controles = {
        "tests": "réussi" if tests_ok else "échoué",
        "secrets": _scan_status(secrets, config.secret_scan_enabled),
        "scan_opencode_json": _scan_status(opencode_json, config.secret_scan_enabled),
        "ecc": "exécuté" if ecc is not None else "désactivé",
        "empreinte": "activée" if config.publish_integrity_check else "désactivée",
        "empreinte_pre_tests": (validated_tree[:12] if validated_tree else "absente"),
        "substitution_git": ("bloquante" if raisons_substitution else "aucune"),
        "octets_travail_index": ("divergence" if any("octets testés" in r or "conversion git" in r for r in reasons)
                                 else ("vérifiés" if (policy_active and baseline_tree is not None and tree is not None) else "non évalués")),
        "politique": f"mode {mode}",
    }
    verdict.blocked = bool(reasons)
    verdict.reasons = tuple(reasons)
    verdict.reason = reasons[0] if reasons else None
    verdict.report = _build_report(
        repo_name, branch_name, decision, baseline_tree, tree, controles=controles,
        raisons=reasons, exceptions=list(decision.exceptions_used),
        mode=mode, allowed_paths=list(config.publish_test_change_allowed_paths),
    )
    # Lot 68 : les signaux informatifs (ex. .gitignore touché) sont visibles dans
    # les logs du run en plus du rapport JSON — « publié sans signal » n'est plus
    # un angle mort silencieux.
    for signal in verdict.report["signaux"]:
        logger.info("[publication] %s : %s", repo_name, signal)
    verdict.report_name = _write_report(config, repo_name, verdict.report)
    return verdict


# --- lot 68 : signaux informatifs du rapport --------------------------------------------------
# Un .gitignore dans le diff ne change aucune décision (catégorie code, comme tout
# fichier racine) mais le scan de secrets porte sur le CONTENU indexé, pas sur les
# règles d'ignore : le rapport porte désormais un signal pour qu'une modification
# d'ignore ne passe plus totalement inaperçue (audit lot 64 : « publié sans signal »).
_GITIGNORE_SIGNAL = (
    ".gitignore ({status}) : les règles d'ignore ne sont pas évaluées par le scan de "
    "secrets (il porte sur le contenu indexé) et ne masquent rien de déjà indexé — "
    "signal informatif, sans effet sur la décision"
)


def _gitignore_signals(decision: PolicyDecision) -> list[str]:
    """Signaux lot 68 : une entrée par .gitignore touché (racine ou imbriqué)."""
    return [
        _GITIGNORE_SIGNAL.format(status=f.status)
        for f in decision.files[:200]
        if f.path == ".gitignore" or f.path.endswith("/.gitignore")
    ]


def _build_report(
    repo_name: str,
    branch_name: str,
    decision: PolicyDecision,
    base_tree: str | None,
    tree: str | None,
    *,
    controles: dict[str, str],
    note: str = "",
    raisons: Sequence[str] = (),
    exceptions: Sequence[str] = (),
    mode: str = "block",
    allowed_paths: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "lot": 40,
        "repo": repo_name,
        "branche": branch_name,
        "decision": "bloque" if decision.blocked or raisons else ("inactif" if note else "publie"),
        "note": note,
        "mode": mode,
        "chemins_autorises": list(allowed_paths),
        "arbre_depart": base_tree,
        "arbre_publie": tree,
        "raisons": list(raisons) or list(decision.reasons),
        "exceptions_utilisees": list(exceptions) or list(decision.exceptions_used),
        # Lot 68 : signaux informatifs (vide si rien à signaler) — la clé est
        # toujours présente pour un rapport au schéma stable.
        "signaux": _gitignore_signals(decision),
        "fichiers": [f.__dict__ for f in decision.files[:200]],
        "controles": controles,
        "horodatage": datetime.now(UTC).isoformat(),
    }


def _write_report(config: Config, repo_name: str, report: dict[str, Any]) -> str | None:
    """Rapport JSON dans STATE_DIR (0600, best-effort : les raisons sont de toute
    façon portées par la note d'issue et le statut du repo)."""
    try:
        path = config.state_root / f".pipeline-publish-report-{repo_name}.json"
        write_state_file(path, json.dumps(report, ensure_ascii=False, indent=2))
        return path.name
    except OSError as exc:
        logger.warning("[publication] rapport non écrit pour %s : %s", repo_name, exc)
        return None


# --- notes GitLab ----------------------------------------------------------------------------
def publication_blocked_issue_note(
    repo_name: str, branch_name: str, reasons: Sequence[str], report_name: str | None,
) -> str:
    listed = "\n".join(f"- {r}" for r in reasons[:20])
    if len(reasons) > 20:
        listed += f"\n- … et {len(reasons) - 20} autre(s) raison(s)"
    report_line = f"\n\nRapport structuré : `{report_name}` (STATE_DIR)." if report_name else ""
    return (
        f"⛔ **Publication bloquée** sur `{repo_name}` (branche `{branch_name}`) : la politique de "
        "publication (lot 40) interdit de pousser ces modifications.\n\n"
        "La barrière de qualité avant push a détecté une modification des tests ou des mécanismes de "
        "validation, un fichier sensible, une config d'agent du dépôt (`AGENTS.md`, `opencode.json`, "
        "`.opencode/`, `.claude/`, `.mcp.json` — agent_rules.md les interdit à l'IA), ou un contenu qui "
        "ne correspond plus à ce qui a été testé. "
        "Rien n'a été poussé. Le mode par défaut « additions » tolère déjà les ajouts purs dans un fichier "
        "de test existant : bloquer signifie qu'une ligne existante a été modifiée ou supprimée, ou qu'un "
        "mécanisme de validation est touché. Pour autoriser explicitement un chemin : "
        "`PUBLISH_TEST_CHANGE_ALLOWED_PATHS` (exceptions traçables) ; mode strict : "
        "`PUBLISH_TEST_CHANGE_MODE=block` ; comportement historique (signalement sans blocage) : "
        "`PUBLISH_TEST_CHANGE_MODE=allow`.\n\n"
        f"{listed}{report_line}"
    )


def publication_invalidated_issue_note(repo_name: str, branch_name: str, detail: str) -> str:
    return (
        f"♻️ **Publication invalidée** sur `{repo_name}` (branche `{branch_name}`) : le contenu du dépôt a "
        "changé entre la fin des tests et le push — ce qui allait être poussé n'est pas ce qui a été testé.\n\n"
        f"Détail : {detail}\n\n"
        "Rien n'a été poussé. Remets `status::todo` pour relancer la tâche : les contrôles repartiront du "
        "contenu actuel."
    )
