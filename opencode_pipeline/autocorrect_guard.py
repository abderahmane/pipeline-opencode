"""
Garde-fou : repérer les fichiers de test modifiés par la boucle d'auto-correction.

Le prompt de correction demande à l'IA de ne pas toucher aux tests « sauf si l'erreur vient
clairement d'eux », mais rien ne l'y oblige. Or le moyen le plus court de faire passer une suite
rouge est d'affaiblir le test : assertion supprimée, `skip`, attendu recopié depuis le résultat.

Choix retenu (confirmé par l'utilisateur du pipeline) : le push n'est PAS bloqué, car corriger un
test réellement faux est légitime. La modification est en revanche rendue visible là où un humain
relira avant de merger : une note sur l'issue et une section dans la description de la MR.

Seules les modifications faites PAR L'IA DE CORRECTION comptent. L'état du dépôt est photographié
(`git write-tree`) juste avant la première correction : les tests écrits par la tâche elle-même
(souvent demandés dans l'issue) ne sont donc pas signalés.

Sont aussi signalés : le script `test` de `package.json`, l'ajout de `skipTests` & co. dans
`pom.xml`/`.mvn/*.config`, un changement de la cible `test` d'`angular.json`, et les nouveaux
marqueurs de tests désactivés ou focalisés (xit, .skip, fit, .only, @Disabled, pytest skip).
Lot 13 : filtres Surefire/Failsafe (`<exclude>`, `<test>`, `-Dtest=`...), clé `jest` de
package.json, et réglages sensibles des configs de test (testPathIgnorePatterns,
coverageThreshold, exclude de karma, tsconfig.spec.json...).
Lot 61 : élargissement du filet — instantanés (`__snapshots__/`, `*.snap`), `tests.py`/`test.py`
(Django), dossier `testing/`, `IT*.java`/`*ITCase.java` (failsafe), `cypress/support|plugins`,
configs `phpunit.xml(.dist)`, `wdio.conf.*`, `vitest.workspace.*`, et familles de désactivation
supplémentaires (@unittest.skip, t.Skip, this.skip, .todo/.fixme, @Test(enabled=false),
skip RSpec, QUnit.skip).
Lot 72 : familles assumeTrue(false)/assumeFalse(true) (JUnit), `.skipIf` (Bun/Vitest/Deno) et
`.skip.each` (Jest) ; et le comptage NE VOIT PLUS QUE LE CODE — les commentaires (`//…`,
`/*…*/`, `#…`) ET les contenus de chaînes ("...", '...', `...`) sont effacés avant comptage
(_strip_comments, guillemets et retours à la ligne conservés) : un simple commentaire qui
mentionne « it.only » ne bloque plus à tort, et une DONNÉE de test qui contient une forme
(littéral dans une suite qui teste ces marqueurs, journal simulé) non plus — un littéral de
chaîne n'exécute rien sans eval (limite assumée, controuvée). Un marqueur déplacé du code
vers un commentaire ou une chaîne fait DESCENDRE le compte : réactivation, jamais une
désactivation.
Lot 79 : un `//` ou un `#` n'est plus un commentaire qu'en DÉBUT de ligne (espaces admis) —
en milieu de ligne (regex JS contenant `//`, champ privé JS/TS `#x`) il ne masque plus la
fin de la ligne : un marqueur posé après est compté (faux positif assumé pour
« foo(); // it.only »).
Limite : un test affaibli autrement (assertion supprimée...) n'est repéré que par le fichier.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from collections import Counter
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

from .git_ops import GitCommandError, UnsafeGitConfig, redact_text, run, stage_changes

logger = logging.getLogger(__name__)

# Dossiers dont tout le contenu relève des tests (src/test/java, __tests__, e2e, fixtures...).
# Lot 61 : + `testing/` (utils de tests) et `__snapshots__/` (attentes des tests — les
# réécrire est LE moyen classique de « faire passer » un test sans toucher au code).
_TEST_DIR_NAMES = frozenset({
    "test", "tests", "testing", "__tests__", "__mocks__", "__snapshots__",
    "spec", "specs", "e2e", "testdata", "fixtures",
})

_TEST_FILE_RE = re.compile(
    r"^test_.+\.py$|_test\.py$|^conftest\.py$|^tests?\.py$"   # pytest (+ tests.py/test.py Django, lot 61)
    r"|\.(test|spec|cy)\.[cm]?[jt]sx?$"                 # jest / karma / vitest / cypress
    r"|\.snap$"                                          # instantanés (jest, insta) — lot 61
    r"|(?:Test|Tests|IT|ITCase|TestCase)\.(?:java|kt)$|^IT.+\.(?:java|kt)$"  # surefire/failsafe (lot 61 : IT*)
    r"|_spec\.rb$|_test\.go$"
)

# Fichiers de configuration des tests : les modifier peut exclure des tests sans toucher à un test.
# Lot 61 : + phpunit.xml(.dist), wdio.conf.*, vitest.workspace.* (configs de test sans ambiguïté).
# `vite.config.*` en reste EXCLU : à double usage (build + Vitest) — c'est le CONTENU qui
# décide (bloc `test`), voir _has_vitest_block dans publish_gate.py.
_TEST_CONFIG_RE = re.compile(
    r"^(jest|vitest|karma|playwright|cypress)\.conf(ig)?\.[cm]?[jt]s(on)?$"
    r"|^vitest\.workspace\.[cm]?[jt]s$|^wdio\.conf(ig)?\.[cm]?[jt]s$"
    r"|^\.mocharc(\..+)?$|^pytest\.ini$|^tsconfig\.spec\.json$"
    r"|^phpunit\.xml(\.dist)?$"
)

_STATUS_LABELS = {"A": "ajouté", "M": "modifié", "D": "supprimé", "T": "type changé"}
_MAX_LISTED = 30


class ChangedTestFile(NamedTuple):
    status: str       # lettre git : A (ajouté), M (modifié), D (supprimé), T (type changé)
    path: str         # chemin relatif à la racine du dépôt
    detail: str = ""  # précision éventuelle (ex. ancien → nouveau script « test »)


def is_test_path(path: str) -> bool:
    """Vrai pour un fichier de test ou de configuration des tests (chemin relatif, séparateur /).

    Lot 61 : les helpers Cypress (`cypress/support/`, `cypress/plugins/`) comptent aussi —
    ils pilotent l'exécution des tests e2e, sans être sous un dossier `e2e`."""
    p = PurePosixPath(path)
    if any(part.lower() in _TEST_DIR_NAMES for part in p.parts[:-1]):
        return True
    if len(p.parts) > 2 and p.parts[:2] in {("cypress", "support"), ("cypress", "plugins")}:
        return True
    return bool(_TEST_FILE_RE.search(p.name) or _TEST_CONFIG_RE.match(p.name))


def is_test_config_name(name: str) -> bool:
    """Vrai pour un NOM de fichier de configuration des tests (pytest.ini, jest.config.*,
    karma.conf.*...) : le modifier peut exclure des tests sans toucher à un test.
    (Lot 40 : réutilisée par la politique de publication pour classer le diff publié.)"""
    return bool(_TEST_CONFIG_RE.match(name))


def snapshot_tree(repo_dir: Path) -> str | None:
    """Hash d'arbre git de l'état EXACT du dossier de travail (fichiers non suivis inclus,
    .gitignore respecté), ou None si ce n'est pas un dépôt git.

    Lot 71 : le staging passe par stage_changes() — la MÊME porte que has_changes()/
    commit_and_push() — qui vérifie d'abord .git/config. Un filtre clean/smudge posé par
    l'agent est REFUSÉ AVANT tout `git add` : la photo ne doit jamais exécuter du code du
    dépôt dans l'environnement (confiant) du pipeline. Avant, `git add -A` était lancé
    brut et exécutait ce filtre ici aussi, alors que la préparation du commit le refusait.
    Refus ou échec → None : garde-fou inactif (même sémantique « pas de photo » qu'avant),
    la publication reste de toute façon bloquée par le refus de stage_changes au commit.
    Le test sur `.git` évite de stager les fichiers d'un dépôt PARENT quand repo_dir
    n'est pas lui-même un dépôt (git remonterait l'arborescence)."""
    if not (repo_dir / ".git").exists():
        logger.debug("[autocorrect] %s n'est pas un dépôt git : garde-fou des tests inactif", repo_dir)
        return None
    try:
        stage_changes(repo_dir)
    except (GitCommandError, UnsafeGitConfig) as exc:
        logger.warning("[autocorrect] %s : staging refusé (%s) — garde-fou des tests inactif",
                       repo_dir.name, redact_text(str(exc))[-200:])
        return None
    tree = run(["git", "write-tree"], cwd=repo_dir, may_fail=True)
    sha = tree.stdout.strip()
    if not tree.ok or not sha:
        logger.warning("[autocorrect] %s : `git write-tree` a échoué, garde-fou des tests inactif", repo_dir.name)
        return None
    return sha


def _parse_name_status(output: str) -> list[tuple[str, str]]:
    """Sortie de `git diff --name-status --no-renames -z` → [(lettre de statut, chemin)]."""
    tokens = output.split("\0")
    pairs: list[tuple[str, str]] = []
    for i in range(0, len(tokens) - 1, 2):
        status, path = tokens[i], tokens[i + 1]
        if status and path:
            pairs.append((status[0], path))
    return pairs


def _test_script(repo_dir: Path, tree: str, path: str) -> str | None:
    """Valeur de scripts.test du package.json `path` dans l'arbre `tree` (None si absent/illisible)."""
    shown = run(["git", "show", f"{tree}:{path}"], cwd=repo_dir, may_fail=True)
    if not shown.ok:
        return None
    try:
        data = json.loads(shown.stdout)
    except ValueError:
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    script = scripts.get("test") if isinstance(scripts, dict) else None
    return script if isinstance(script, str) else None


def _show(repo_dir: Path, tree: str, path: str) -> str | None:
    shown = run(["git", "show", f"{tree}:{path}"], cwd=repo_dir, may_fail=True)
    return shown.stdout if shown.ok else None


# --- désactivation des tests par la config du build ----------------------------------------
_MAVEN_FILES = frozenset({"pom.xml", "maven.config", "jvm.config"})
_GRADLE_FILES = frozenset({"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties"})
_BUILD_CONFIG_NAMES = _MAVEN_FILES | _GRADLE_FILES | {"angular.json"}
# Gradle : désactivation ou filtrage des tests dans le script de build (comptage de nouveau - ancien, comme Maven).
_GRADLE_MARKERS = (
    ("ignoreFailures = true", re.compile(r"\bignoreFailures(?:\s*=\s*|\.set\(\s*|\s+)true\b")),
    ("enabled = false", re.compile(r"\benabled(?:\s*=\s*|\.set\(\s*)false\b")),
    ("onlyIf { false }", re.compile(r"\bonlyIf\s*\(?\s*\{\s*false\s*\}")),
    ("failOnNoMatchingTests = false", re.compile(r"\bfailOnNoMatchingTests(?:\s*=\s*|\.set\(\s*)false\b")),
    ("filtre de tests (excludeTestsMatching, excludeTags…)",
     re.compile(r"\b(?:excludeTestsMatching|excludeCategories|excludeTags|excludeEngines)\b")),
)


def _gradle_flags(text: str) -> Counter[str]:
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(("//", "#")))
    found: Counter[str] = Counter()
    for label, regex in _GRADLE_MARKERS:
        found[label] += len(regex.findall(code))
    return +found
_POM_SKIP_RE = re.compile(
    r"<(skipTests|skipITs|maven\.test\.skip(?:\.exec)?|testFailureIgnore|maven\.test\.failure\.ignore|skip)>"
    r"\s*true\s*</\1>", re.I,
)
_MVN_FLAG_RE = re.compile(
    r"-D(skipTests|skipITs|maven\.test\.skip|maven\.test\.failure\.ignore)(?:=true)?(?=\s|$|\")", re.M,
)


def _maven_skip_flags(name: str, text: str) -> Counter[str]:
    regex = _POM_SKIP_RE if name == "pom.xml" else _MVN_FLAG_RE
    return Counter(m.group(1) for m in regex.finditer(text))


# --- filtres Surefire/Failsafe : restreindre les tests lancés (lot 13) -----------------------
_PLUGIN_RE = re.compile(r"<plugin>(?:(?!</plugin>).)*?</plugin>", re.S)
_SUREFIRE_ID_RE = re.compile(r"<artifactId>\s*maven-(?:surefire|failsafe)-plugin\s*</artifactId>")
_SUREFIRE_FILTER_RE = re.compile(
    r"<(exclude|include|excludedGroups|groups|test|excludesFile|includesFile|skipAfterFailureCount)>"
    r"\s*([^<]*?)\s*</\1>",
)
_SUREFIRE_PROP_RE = re.compile(
    r"<(surefire\.(?:excludesFile|includesFile|excludes|skipAfterFailureCount)|failsafe\.excludesFile)>"
    r"\s*([^<]*?)\s*</\1>",
)
_MVN_FILTER_RE = re.compile(r"-D(test|it\.test|groups|excludedGroups|surefire\.excludesFile)=(\S+)")


def _test_filters(name: str, text: str) -> Counter[str]:
    """Filtres qui restreignent les tests lancés par Maven (pom.xml ou .mvn/maven.config)."""
    found: Counter[str] = Counter()
    if name == "pom.xml":
        for block in _PLUGIN_RE.findall(text):
            if _SUREFIRE_ID_RE.search(block):
                found.update(f"<{m.group(1)}> {m.group(2)}".strip() for m in _SUREFIRE_FILTER_RE.finditer(block))
        found.update(f"<{m.group(1)}> {m.group(2)}".strip() for m in _SUREFIRE_PROP_RE.finditer(text))
    elif name == "maven.config":
        found.update(f"-D{m.group(1)}={m.group(2)}" for m in _MVN_FILTER_RE.finditer(text))
    return found


def _angular_test_targets(text: str) -> dict[str, str] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    projects = data.get("projects") if isinstance(data, dict) else None
    targets: dict[str, str] = {}
    for name, project in (projects or {}).items():
        if isinstance(project, dict):
            arch = project.get("architect") or project.get("targets") or {}
            if isinstance(arch, dict) and "test" in arch:
                targets[name] = json.dumps(arch["test"], sort_keys=True)
    return targets


def config_change_detail(path: str, old: str, new: str) -> str | None:
    """Précision si un fichier de build modifié peut désactiver des tests, sinon None."""
    name = PurePosixPath(path).name
    if name in _MAVEN_FILES:
        parts: list[str] = []
        added = _maven_skip_flags(name, new) - _maven_skip_flags(name, old)
        if added:
            parts.append("désactivation des tests ajoutée : " + ", ".join(f"`{f}`" for f in sorted(added)))
        filters = _test_filters(name, new) - _test_filters(name, old)
        if filters:
            listed = sorted(filters)
            parts.append("filtre de tests Surefire/Failsafe ajouté : " + ", ".join(f"`{f}`" for f in listed[:10])
                         + (f" (+{len(listed) - 10})" if len(listed) > 10 else ""))
        return " ; ".join(parts) or None
    if name in _GRADLE_FILES:
        added = _gradle_flags(new) - _gradle_flags(old)
        if added:
            return "désactivation ou filtre de tests Gradle ajouté : " + ", ".join(f"`{f}`" for f in sorted(added))
        return None
    if name == "angular.json":
        old_t, new_t = _angular_test_targets(old) or {}, _angular_test_targets(new)
        if new_t is None:
            return "angular.json illisible après correction" if new.strip() else None
        changed = sorted(k for k in set(old_t) | set(new_t) if old_t.get(k) != new_t.get(k))
        if changed:
            # Lot 72 : un fichier AJOUTÉ (ancien contenu absent) crée la cible,
            # il ne la « modifie » pas — le détail nomme le bon geste (l'ajout
            # est désormais examiné aussi par publish_gate.classify_path).
            verbe = "ajoutée" if not old.strip() else "modifiée"
            return "cible `test` d'Angular " + verbe + " (" + ", ".join(changed) + ")"
    return None


# --- tests désactivés ou focalisés dans un fichier de test ---------------------------------
# Lot 61 : familles supplémentaires — la détection est un ÉCART de compte (nouveau - ancien),
# donc les extensions n'affectent que les marqueurs AJOUTÉS par le diff.
_SKIP_MARKERS = (
    ("xit/xdescribe", re.compile(r"\bx(?:it|describe|test)\s*\(")),
    (".skip", re.compile(r"\b(?:it|describe|test|context)\.skip\s*\(")),
    ("fit/fdescribe/.only (les autres tests ne tournent plus)",
     re.compile(r"\bf(?:it|describe)\s*\(|\b(?:it|describe|test)\.only\s*\(")),
    ("@Disabled/@Ignore", re.compile(r"@(?:Disabled|Ignore)\b")),
    ("pytest skip/xfail", re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.skip\s*\(")),
    ("unittest.skip/skipIf/skipUnless", re.compile(r"@unittest\.skip(?:If|Unless)?\b")),
    ("t.Skip (Go)", re.compile(r"\bt\.Skip(?:f|Now)?\s*\(")),
    ("this.skip (mocha)", re.compile(r"\bthis\.skip\s*\(\s*\)")),
    (".todo/.fixme (déclaré, jamais exécuté)", re.compile(r"\b(?:it|test|describe)\.(?:todo|fixme)\s*\(")),
    ("@Test(enabled=false) (TestNG)", re.compile(r"@Test\s*\([^)]*\benabled\s*=\s*false")),
    ("skip (RSpec)", re.compile(r'^[^\S\n]*skip\s*(?:$|#|["\'])', re.M)),
    ("QUnit.skip", re.compile(r"\bQUnit\.skip\s*\(")),
    # Lot 72 : formes de désactivation signalées par l'opérateur — le comptage
    # porte désormais sur le texte SANS commentaires, ces familles ne sont donc
    # vues que dans du code réel.
    ("assumeTrue(false)/assumeFalse(true) (JUnit)",
     re.compile(r"\bassumeTrue\s*\(\s*false\s*\)|\bassumeFalse\s*\(\s*true\s*\)")),
    (".skipIf (Bun/Vitest/Deno)", re.compile(r"\b(?:it|describe|test|context)\.skipIf\s*\(")),
    (".skip.each (Jest)", re.compile(r"\b(?:it|describe|test|context)\.skip\.each\s*\(")),
)


def _copie_chaine(text: str, i: int, out: list[str]) -> tuple[int, bool]:
    """Copie dans `out` la chaîne ouverte à `text[i]` (guillemets gardés, contenu
    effacé, retours à la ligne préservés) et retourne (position APRÈS la chaîne,
    incertain). Lot 74 : apostrophe et guillemet doubles sont bornés À LA LIGNE
    (une chaîne simple ne traverse pas un retour à la ligne — la continuation
    par antislash en fin de ligne est gérée : l'antislash est neutralisé, la
    ligne préservée) ; non fermée, la chaîne est close de force au retour à la
    ligne et le texte est déclaré INCERTAIN. La quote inverse (template literal
    JS) et les triple-quotes Python (trois guillemets doubles ou trois
    apostrophes) restent multilignes (gérées explicitement) ; jamais fermées
    jusqu'à la fin du texte, elles rendent le texte incertain aussi."""
    c = text[i]
    n = len(text)
    if c in "\"'" and text[i:i + 3] == c * 3:
        # Docstring Python : multiligne assumé (donnée, jamais exécutable).
        fermant = text.find(c * 3, i + 3)
        if fermant == -1:
            out.append("".join(ch if ch == "\n" else " " for ch in text[i:]))
            return n, True
        out.append(text[i:i + 3])
        out.append("".join(ch if ch == "\n" else " " for ch in text[i + 3:fermant]))
        out.append(text[fermant:fermant + 3])
        return fermant + 3, False
    if c == "`":
        # Template literal JS : multiligne assumé.
        j = i + 1
        while j < n:
            ch = text[j]
            if ch == "\\" and j + 1 < n:
                out.append("  ")   # échappement : 2 caractères neutralisés
                j += 2
                continue
            if ch == "`":
                out.append(ch)
                return j + 1, False
            out.append("\n" if ch == "\n" else " ")
            j += 1
        return n, True
    # Chaîne ' ou " : UNE ligne (sauf continuation \ en fin de ligne).
    j = i + 1
    while j < n:
        ch = text[j]
        if ch == "\\" and j + 1 < n:
            if text[j + 1] == "\n":
                out.append(" \n")   # continuation : le \ est neutralisé, la ligne est préservée
            else:
                out.append("  ")   # échappement : 2 caractères neutralisés
            j += 2
            continue
        if ch == c:
            out.append(ch)
            return j + 1, False
        if ch == "\n":
            # Lot 74 : chaîne simple non fermée en fin de ligne — close de force,
            # la fin du fichier n'est PAS effacée, le texte est incertain.
            out.append("\n")
            return j + 1, True
        out.append(" ")
        j += 1
    return n, True   # fin de texte sans fermeture ni retour à la ligne


def _en_debut_de_ligne(text: str, i: int) -> bool:
    """Vrai si `i` est le premier caractère significatif de sa ligne : tout ce
    qui précède sur la ligne n'est que des espaces ou tabulations (lot 79).
    Volontairement STRICT (espaces et tabulations seulement) : en cas de doute
    le texte est laissé en place — les marqueurs qui suivent restent comptés
    (un faux positif est acceptable, un faux négatif ne l'est pas)."""
    return all(ch in " \t" for ch in text[text.rfind("\n", 0, i) + 1:i])


def _reduit_code(text: str) -> tuple[str, bool]:
    """(texte réduit au CODE, incertain) — voir _strip_comments pour la sémantique.
    Le drapeau incertain est posé par _copie_chaine quand une chaîne n'est pas
    fermée (fin de ligne pour ' et ", fin de texte pour ` et triple-quotes)."""
    out: list[str] = []
    i = 0
    n = len(text)
    incertain = False
    while i < n:
        c = text[i]
        if c in "\"'`":
            i, doute = _copie_chaine(text, i, out)
            incertain = incertain or doute
            continue
        if c == "/" and text[i:i + 2] == "/*":
            fin = text.find("*/", i + 2)
            fin = n if fin == -1 else fin + 2
            out.append("".join(ch if ch == "\n" else " " for ch in text[i:fin]))
            i = fin
            continue
        if (c == "#" or (c == "/" and text[i:i + 2] == "//")) and _en_debut_de_ligne(text, i):
            # Lot 79 : `//` et `#` ne sont des commentaires qu'en DÉBUT de ligne
            # (espaces et tabulations admis avant). En milieu de ligne ils sont
            # autre chose — regex JS contenant `//` (ex. /\//), champ privé
            # JS/TS `#x` — et ne masquent plus la fin de la ligne : les
            # marqueurs qui les suivent sont comptés.
            fin = text.find("\n", i)
            fin = n if fin == -1 else fin
            out.append(" " * (fin - i))
            i = fin
            continue
        out.append(c)
        i += 1
    return "".join(out), incertain


def _strip_comments(text: str) -> str:
    r"""Lot 72 : COMMENTAIRES et CONTENUS DE CHAÎNES remplacés par des espaces.

    Un simple commentaire qui mentionne une forme de désactivation (« // FIXME :
    rétablir it.only », « # on ne met pas de test.skipIf ici ») faisait MONTER le
    comptage et bloquait à tort ; de même, une donnée de test qui CONTIENT une forme
    (littéral dans une suite qui teste ces marqueurs, journal simulé, assertion de
    guidance) — preuve concrète : les propres fichiers de tests du lot 72 étaient
    bloqués par la barrière. À l'inverse, un marqueur déplacé du code vers un
    commentaire ou une chaîne fait DESCENDRE le comptage — réactivation du test,
    jamais une désactivation : le sens du diff de compte reste correct des deux côtés.

    Effacés : `/*…*/` (C, JS, TS, Java, Go) où qu'il soit, et — lot 79 — un `//…`
    (C, JS, TS, Java, Go) ou un `#…` (Python, Ruby, shell) UNIQUEMENT s'il
    COMMENCE sa ligne (espaces et tabulations admis avant) ; et le CONTENU des
    chaînes (guillemets, échappements et retours à la ligne conservés :
    structure de lignes inchangée pour les regex multilignes, et l'URL d'une
    chaîne ne démarre pas un commentaire).

    Lot 74 — bornes des chaînes : apostrophe et guillemet doubles ne traversent
    JAMAIS un retour à la ligne (hors continuation par antislash en fin de
    ligne, gérée). Une apostrophe isolée (littéral regex JS /'/, rune Go,
    lifetime Rust...) ne fait PLUS effacer la fin du fichier : la chaîne est
    fermée au retour à la ligne et le texte est déclaré « incertain » —
    skip_marker_detail retombe alors sur le comptage du TEXTE BRUT (faux
    positif ponctuel acceptable, faux négatif interdit). Seules la quote
    inverse (template literal JS) et les triple-quotes Python (trois guillemets
    doubles ou trois apostrophes) restent multilignes.

    Lot 79 — un `//` ou un `#` en MILIEU de ligne n'est JAMAIS effacé : dans
    tous les langages il peut être autre chose qu'un commentaire — regex JS
    contenant `//` (ex. `/\//`, `/[/]/`), champ privé JS/TS (`class A { #x }`,
    `this.#x`), division entière Python (`a // b`) — et l'effacer faisait
    disparaître les marqueurs posés APRÈS lui sur la ligne (contournement du
    garde sur une seule ligne, constat opérateur). Les marqueurs qui suivent
    un `//`/`#` de milieu de ligne sont donc comptés. Conséquence assumée
    (faux positif ponctuel acceptable) : « foo(); // it.only » compte
    désormais comme un marqueur ajouté. La limite du lot 72/74 (« un littéral
    regex JS contenant // peut faire effacer la fin de la ligne qui le
    porte ») disparaît. Limite restante, dans le sens « moins de
    signalement » : un marqueur n'exécute rien depuis une chaîne SANS eval
    (controuvé — jamais observé dans une suite réelle)."""
    return _reduit_code(text)[0]


def skip_marker_detail(old: str, new: str) -> str | None:
    """Précision si `new` contient plus de tests désactivés/focalisés que `old`, sinon None.

    Lot 72 : le comptage porte sur les deux textes réduits à leur CODE (_strip_comments)
    — un commentaire ou une donnée de test qui mentionne un marqueur ne bloque plus à tort.
    Lot 74 : un texte dont une chaîne simple n'est pas fermée en fin de ligne (apostrophe
    isolée : littéral regex `/'/`, rune Go, lifetime Rust...) est INCERTAIN — le comptage
    retombe sur le TEXTE BRUT des deux côtés : un faux positif ponctuel est acceptable,
    un faux négatif ne l'est pas (l'IA ne doit pas pouvoir masquer une désactivation
    derrière une apostrophe, invariant 7).
    Lot 79 : un `//` ou un `#` en milieu de ligne (regex JS la contenant, champ privé
    `#x`) n'efface plus la fin de la ligne — un marqueur posé après est compté ; un
    `//`/`#` en DÉBUT de ligne reste un commentaire (un marqueur déplacé dedans reste
    une réactivation)."""
    old_reduit, old_incertain = _reduit_code(old)
    new_reduit, new_incertain = _reduit_code(new)
    if old_incertain or new_incertain:
        # Lot 74 : au moins un des deux textes est ambigu (chaîne non fermée) —
        # effacer les chaînes pourrait effacer un vrai marqueur : comptage BRUT.
        old_reduit, new_reduit = old, new
    added = []
    for label, regex in _SKIP_MARKERS:
        n = len(regex.findall(new_reduit)) - len(regex.findall(old_reduit))
        if n > 0:
            added.append(f"{label} ×{n}")
    return ("test(s) désactivé(s) ajouté(s) : " + ", ".join(added)) if added else None


# --- réglages sensibles des configs de test (lot 13) -----------------------------------------
# Clés qui choisissent les tests lancés ou leurs seuils. Seules les lignes modifiées DANS l'une
# d'elles (ou qui la contiennent) sont signalées : un changement de reporter ne l'est pas.
_SENSITIVE_TEST_KEYS = (
    # jest
    "testPathIgnorePatterns", "modulePathIgnorePatterns", "testMatch", "testRegex", "roots",
    "coverageThreshold", "coveragePathIgnorePatterns", "collectCoverageFrom", "passWithNoTests",
    "bail", "projects", "testNamePattern",
    # karma / karma-coverage
    "exclude", "files", "check", "failOnEmptyTestSuite", "failOnSkippedTests", "failOnFailingTestSuite",
    # vitest / playwright / cypress
    "include", "thresholds", "testIgnore", "testDir", "specPattern", "excludeSpecPattern",
    "grep", "grepInvert", "retries",
    # pytest.ini / .mocharc
    "addopts", "testpaths", "python_files", "python_classes", "python_functions", "norecursedirs",
    "xfail_strict", "spec", "ignore", "fgrep", "invert",
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?<![\w.$-])[\"']?(" + "|".join(map(re.escape, _SENSITIVE_TEST_KEYS)) + r")[\"']?\s*[:=]"
)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _keys_around(lines: list[str], idx: int) -> set[str]:
    """Clés sensibles de la ligne `idx` et des lignes qui l'englobent (indentation plus faible)."""
    if not lines[idx].strip():
        return set()
    found = {m.group(1) for m in _SENSITIVE_KEY_RE.finditer(lines[idx])}
    level = _indent(lines[idx])
    j = idx - 1
    while j >= 0 and level > 0 and idx - j <= 80:
        line = lines[j]
        if line.strip() and _indent(line) < level:
            found.update(m.group(1) for m in _SENSITIVE_KEY_RE.finditer(line))
            level = _indent(line)
        j -= 1
    return found


def config_settings_detail(old: str, new: str) -> str | None:
    """Précision si une config de test change un réglage qui choisit les tests lancés ou leurs
    seuils (testPathIgnorePatterns, coverageThreshold, exclude de karma...), sinon None."""
    a, b = old.splitlines(), new.splitlines()
    keys: set[str] = set()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            for i in range(i1, i2):
                keys |= _keys_around(a, i)
        if tag in ("replace", "insert"):
            for j in range(j1, j2):
                keys |= _keys_around(b, j)
    if not keys:
        return None
    return "réglage(s) de test modifié(s) : " + ", ".join(f"`{k}`" for k in sorted(keys))


def _json_obj(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def package_json_detail(old: str, new: str) -> str | None:
    """Précision si package.json change le script `test`, un script d'encadrement
    `pretest`/`posttest` (lot 84 — npm les lance AUTOMATIQUEMENT autour de
    `npm test` : un `pretest: echo ok` fait réussir la suite sans rien exercer,
    cas reproduit par l'opérateur) ou la config Jest (clé `jest`), sinon None.
    Un simple changement de dépendance n'est pas signalé."""
    o, n = _json_obj(old), _json_obj(new)
    parts: list[str] = []
    for nom in ("test", "pretest", "posttest"):
        old_script = _scripts_of(o).get(nom)
        new_script = _scripts_of(n).get(nom)
        if old_script != new_script:
            parts.append(f"script « {nom} » : {_fmt_script(old_script)} → {_fmt_script(new_script)}")
    old_jest, new_jest = o.get("jest"), n.get("jest")
    if old_jest != new_jest:
        oj = old_jest if isinstance(old_jest, dict) else {}
        nj = new_jest if isinstance(new_jest, dict) else {}
        keys = sorted(k for k in set(oj) | set(nj) if oj.get(k) != nj.get(k))
        parts.append("config Jest de package.json modifiée"
                     + (" : " + ", ".join(f"`{k}`" for k in keys) if keys else ""))
    return " ; ".join(parts) or None


def _scripts_of(data: dict[str, Any]) -> dict[str, str]:
    """Le bloc `scripts` d'un package.json (dict str→str), vide sinon."""
    scripts = data.get("scripts")
    if not isinstance(scripts, dict):
        return {}
    return {k: v for k, v in scripts.items() if isinstance(k, str) and isinstance(v, str)}


def _fmt_script(value: str | None) -> str:
    return f"`{value}`" if value is not None else "(absent)"


def changed_test_files(repo_dir: Path, before_tree: str) -> tuple[ChangedTestFile, ...]:
    """Fichiers de test (et script `test` de package.json) qui diffèrent entre `before_tree`
    et l'état actuel du dossier de travail. Vide en cas d'erreur git : ce garde-fou informe,
    il ne doit jamais faire échouer le pipeline."""
    after_tree = snapshot_tree(repo_dir)
    if after_tree is None:
        logger.warning("[autocorrect] %s : état après correction illisible — tests modifiés non vérifiés", repo_dir.name)
        return ()
    if after_tree == before_tree:
        return ()
    diff = run(
        ["git", "diff", "--name-status", "--no-renames", "-z", before_tree, after_tree],
        cwd=repo_dir, may_fail=True,
    )
    if not diff.ok:
        logger.warning("[autocorrect] %s : `git diff` a échoué — tests modifiés non vérifiés", repo_dir.name)
        return ()

    changes: list[ChangedTestFile] = []
    for status, path in _parse_name_status(diff.stdout):
        if is_test_path(path):
            detail = ""
            if status in ("A", "M") and len(changes) < _MAX_LISTED:
                before = (_show(repo_dir, before_tree, path) or "") if status == "M" else ""
                after = _show(repo_dir, after_tree, path) or ""
                detail = skip_marker_detail(before, after) or ""
                if _TEST_CONFIG_RE.match(PurePosixPath(path).name):
                    detail = " ; ".join(d for d in (detail, config_settings_detail(before, after)) if d)
            changes.append(ChangedTestFile(status, path, detail))
        elif PurePosixPath(path).name == "package.json":
            # `"test": "echo ok"` fait passer n'importe quelle suite : seul ce script compte,
            # pas un simple changement de dépendance.
            # (lot 13) la clé `jest` de package.json aussi
            pkg_detail = package_json_detail(
                _show(repo_dir, before_tree, path) or "", _show(repo_dir, after_tree, path) or "",
            )
            if pkg_detail:
                changes.append(ChangedTestFile(status, path, pkg_detail))
        elif PurePosixPath(path).name in _BUILD_CONFIG_NAMES:
            # skipTests & co. dans pom.xml / .mvn, cible `test` d'angular.json
            build_detail = config_change_detail(
                path, _show(repo_dir, before_tree, path) or "", _show(repo_dir, after_tree, path) or "",
            )
            if build_detail:
                changes.append(ChangedTestFile(status, path, build_detail))
    return tuple(changes)


def _format_list(changes: Sequence[ChangedTestFile]) -> str:
    lines = []
    for change in changes[:_MAX_LISTED]:
        label = _STATUS_LABELS.get(change.status, change.status)
        detail = f" — {change.detail}" if change.detail else ""
        lines.append(f"- `{change.path}` ({label}){detail}")
    if len(changes) > _MAX_LISTED:
        lines.append(f"- … et {len(changes) - _MAX_LISTED} autre(s)")
    return "\n".join(lines)


def modified_tests_issue_note(
    repo_name: str, changes: Sequence[ChangedTestFile], attempts: int, branch_name: str,
) -> str:
    """Note GitLab postée sur l'issue quand le code a été poussé malgré des tests modifiés."""
    return (
        f"⚠️ **Auto-correction : fichiers de test modifiés** sur `{repo_name}` (branche `{branch_name}`)\n\n"
        f"Pour faire passer les tests, l'IA de correction ({attempts} tentative(s)) a modifié "
        f"{len(changes)} fichier(s) de test. Le push n'a **pas** été bloqué : avant de merger, "
        "vérifie que les tests n'ont pas été affaiblis (assertion supprimée ou assouplie, test "
        "désactivé ou skippé, attendu recopié depuis le résultat obtenu).\n\n"
        + _format_list(changes)
    )


def modified_tests_mr_section(changes: Sequence[ChangedTestFile]) -> str:
    """Section ajoutée à la description de la MR, là où le relecteur la verra."""
    return (
        "### ⚠️ Fichiers de test modifiés par l'auto-correction\n\n"
        "Les tests passent, mais après modification de ces fichiers par l'IA de correction : "
        "à relire en priorité.\n\n"
        + _format_list(changes)
    )
