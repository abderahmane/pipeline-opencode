"""Panne d'environnement vs bug de code : ne JAMAIS lancer l'auto-correction sur l'environnement.

L'auto-correction envoie l'erreur des tests à un modèle IA qui modifie le code. Or certaines
pannes n'ont AUCUN rapport avec le code : lui demander de « corriger » brûle le budget
d'essais sur du code sain (voire l'affaiblit) et masque la vraie cause. Ce module reconnaît
les familles de pannes d'environnement suivantes, à partir de la SORTIE des tests (seule la
fin est examinée, comme pour resources.memory_failure_reason) :

- disque plein (ENOSPC / « No space left on device ») ;
- registre npm inaccessible (timeout/connexion refusée vers registry.npmjs.org, « npm error
  network »...) — mais PAS un lockfile désynchronisé (EUSAGE) ni un package.json cassé
  (EJSONPARSE) : ceux-là sont corrigibles par l'IA ;
- navigateur indisponible (sandbox Chromium « No usable sandbox », lancement Playwright
  impossible) — un crash navigateur faute de mémoire reste classé OOM par resources.py,
  consulté AVANT ce module ;
- dépendances impossibles à résoudre côté Maven (dépôt inaccessible) ;
- paquet npm manquant : « Cannot find module 'lodash' » (nom nu) signale une dépendance non
  installée — panne d'environnement. Un import RELATIF manquant (« Cannot find module
  './utils' ») est un bug du CODE, à corriger par l'IA : il est volontairement ignoré ici.

Classification prudente : en cas de doute, retourner None (bug de code présumé) vaut mieux
qu'une panne d'environnement silencieusement traitée comme du code.

Lot 72 — un MÊME message peut figurer dans la sortie sans être bloquant : un test qui
SIMULE l'erreur (nom de cas « should handle ENOSPC », assertion, journal de l'application
sous test, « npm ERR! network » attendu) l'imprime au MILIEU de l'exécution, et les tests
continuent jusqu'au VERDICT du runner. Ce verdict imprimé APRÈS la dernière occurrence du
message prouve que la panne n'a rien interrompu : l'échec final est un bug de code, le
classifieur renvoie None et l'auto-correction se lance (avant : 0 tentative, budget brûlé
sur du code sain). Ce garde-fou ne s'applique qu'aux familles disque plein et registre npm
citées par l'opérateur ; les autres gardent leur comportement.
"""
from __future__ import annotations

import re
from typing import NamedTuple

from .git_ops import CmdResult

_TAIL_CHARS = 20000

DISK_FULL = "disque plein"
NPM_REGISTRY = "registre npm inaccessible"
BROWSER = "navigateur indisponible"
MAVEN_DEPS = "dépôt Maven inaccessible"
MISSING_PACKAGE = "paquet npm manquant"


class EnvFailure(NamedTuple):
    kind: str    # une des constantes ci-dessus
    reason: str  # cause lisible pour les notes/Telegram


_DISK_FULL_RE = re.compile(r"No space left on device|ENOSPC", re.IGNORECASE)

# Erreurs réseau npm : codes système et URL de registre à moins de 200 caractères l'un de
# l'autre (npm 9+ les imprime sur des lignes adjacentes), ou « npm error network » (npm >= 9)
# / « npm ERR! network » (npm <= 8).
_NETWORK_CODE = r"(?:ETIMEDOUT|ECONNRESET|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|EPROTO|ENOTUNREACH|ENETUNREACH)"
_NPM_REGISTRY_RE = re.compile(
    rf"{_NETWORK_CODE}[\s\S]{{0,200}}registry\.(?:npmjs\.org|npmjs\.com)"
    rf"|registry\.(?:npmjs\.org|npmjs\.com)[\s\S]{{0,200}}{_NETWORK_CODE}"
    r"|npm (?:ERR!|error) (?:code )?network"
    r"|network request to [\s\S]{0,200}registry\.",
    re.IGNORECASE,
)

# Pannes de navigateur NON couvertes par resources.memory_failure_reason (OOM) :
# sandbox absent, lancement impossible, dépendances système manquantes.
_BROWSER_RE = re.compile(
    r"No usable sandbox"
    r"|Failed to (?:launch|start) (?:the )?browser"
    r"|Failed to start Chromium"
    r"|browser process (?:exited|closed) unexpectedly"
    r"|DevToolsActivePort file doesn'?t exist"
    r"|Cannot start ChromeHeadless"
    r"|chrome-launcher[^\n]{0,80}(?:error|failed)"
    r"|Host system is missing dependencies"
    r"|Executable doesn'?t exist",
    re.IGNORECASE,
)

_MAVEN_DEPS_RE = re.compile(
    r"Could not resolve dependencies|Non-resolvable (?:parent )?POM"
    r"|Could not transfer artifact|Could not find artifact"
    # Gradle : résolution des dépendances/plugins ou téléchargement impossible.
    r"|Could not resolve all (?:files|dependencies|artifacts) for configuration"
    r"|Could not (?:GET|HEAD) 'https?://",
    re.IGNORECASE,
)

# Lot 72 : verdicts de runner de tests. Présent APRÈS la dernière occurrence d'un
# message d'environnement, il prouve que les tests ont continué et produit un
# résultat : le message n'était pas bloquant (imprimé par un test qui simule
# l'erreur), l'échec final est un bug de code. Sous-ensemble des formats les plus
# courants (jest/vitest/mocha/pytest) ; un runner non couvert conserve le
# comportement antérieur (le doute ne desserre jamais la famille).
_TEST_VERDICT_RE = re.compile(
    r"^\s*Tests?\s*:?\s+\d"                            # jest « Tests: 2 failed, 100 passed » / vitest « Tests  1 failed »
    r"|^\s*Test Files\s*:?\s+\d"                       # vitest « Test Files  1 failed »
    r"|^\s*\d+ (?:passing|failing|pending|skipped)\b"  # mocha « 2 passing », « 1 failing »
    r"|={3,}\s*\d+ (?:failed|passed)"                  # pytest « ===== 1 failed, 2 passed in 0.53s ===== »
    r"|short test summary info"                        # pytest (bloc de résumé)
    ,
    re.MULTILINE | re.IGNORECASE,
)


def _derniere_occurrence(regex: re.Pattern[str], texte: str) -> re.Match[str] | None:
    """Dernière occurrence de `regex` dans `texte` (None s'il n'y en a aucune)."""
    derniere: re.Match[str] | None = None
    for m in regex.finditer(texte):
        derniere = m
    return derniere


def _suivi_d_un_verdict_de_tests(tail: str, occurrence: re.Match[str]) -> bool:
    """Lot 72 : True si un verdict de runner apparaît APRÈS la fin de `occurrence`.

    Les tests ont alors continué après le message d'environnement : il n'était pas
    bloquant (simulé par un test), l'échec final est un bug de code."""
    return bool(_TEST_VERDICT_RE.search(tail, occurrence.end()))


# « Cannot find module 'x' » (Node/CommonJS), « Cannot find package 'x' » (Node ESM),
# « Cannot resolve module 'x' » (Jest/webpack).
_CANNOT_FIND_RE = re.compile(r"Cannot (?:find|resolve) (?:module|package)\s+['\"]([^'\"]+)['\"]", re.IGNORECASE)


def _is_relative(specifier: str) -> bool:
    """Import relatif (ou alias de bundler) : bug du code, PAS une panne d'environnement."""
    return specifier.startswith(("./", "../", "/", "~/", "@/", "#"))


def classify_env_failure(result: CmdResult) -> EnvFailure | None:
    """Panne d'environnement reconnaissable dans la sortie des tests, sinon None.

    Un import relatif manquant (bug de code) présent dans la sortie l'emporte : s'il y a
    À LA FOIS un paquet nu manquant et un import relatif manquant, c'est une exécution
    mêlant les deux — l'IA a au moins un vrai bug à corriger."""
    if result.ok:
        return None
    tail = ((result.stdout or "")[-_TAIL_CHARS:]) + "\n" + ((result.stderr or "")[-_TAIL_CHARS:])

    # Lot 72 : une famille n'est retenue que si sa DERNIÈRE occurrence n'est suivie
    # d'aucun verdict de runner — sinon le message a été imprimé par un test qui
    # simule l'erreur et l'exécution a continué (bug de code, auto-correction). Un
    # message réellement bloquant (installation, écriture du rapport) termine la
    # sortie : aucune occurrence après lui, aucune famille desserrée à tort.
    disque = _derniere_occurrence(_DISK_FULL_RE, tail)
    if disque is not None and not _suivi_d_un_verdict_de_tests(tail, disque):
        return EnvFailure(DISK_FULL, "disque plein (No space left on device)")
    npm = _derniere_occurrence(_NPM_REGISTRY_RE, tail)
    if npm is not None and not _suivi_d_un_verdict_de_tests(tail, npm):
        return EnvFailure(NPM_REGISTRY, "registre npm inaccessible (réseau, timeout ou refus de connexion)")
    if _BROWSER_RE.search(tail):
        return EnvFailure(BROWSER, "navigateur indisponible (sandbox Chromium ou lancement Playwright impossible)")
    if _MAVEN_DEPS_RE.search(tail):
        return EnvFailure(MAVEN_DEPS, "dépôt Maven inaccessible (dépendances non résolues)")

    missing_relative = False
    missing_bare: str | None = None
    for match in _CANNOT_FIND_RE.finditer(tail):
        specifier = match.group(1)
        if _is_relative(specifier):
            missing_relative = True
            break
        if missing_bare is None:
            missing_bare = specifier
    if missing_relative:
        return None
    if missing_bare is not None:
        return EnvFailure(
            MISSING_PACKAGE,
            f"paquet npm manquant : « {missing_bare} » n'est pas installé (dépendance absente du "
            "lockfile ou installation incomplète — ce n'est PAS un import relatif de code)",
        )
    return None
