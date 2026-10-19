"""Lecture stricte des variables d'environnement booléennes et à choix (lot 50).

Avant ce module, chaque champ booléen parseait l'environnement à sa main, avec
des dialectes divergents : `in ("1", "true", "yes")` ici, `not in ("0", "false",
"no", "off")` là, `"on"` accepté pour SHOW_COMMANDS mais refusé pour
AGENT_ALLOW_GIT_WRITE, `"non"` accepté par OPENCODE_FAIL_FAST seul. Conséquence
de sécurité : toute valeur hors du dialecte local — une coquille (`ture`),
une autre langue (`oui`), `on`, ou une valeur vide — basculait la variable sur
sa valeur « tout-venant », donc DÉSACTIVAIT silencieusement les protections
optimistes (`SECRET_SCAN_ENABLED=` coupait le scan de secrets, `DRY_RUN=on`
donnait un faux mode test) et activait silencieusement les contournements.

Dialecte canonique, unique et documenté (README « Profil de sécurité ») :
  - vrai  : 1, true, yes, on   (casse et espaces d'extrémité ignorés)
  - faux  : 0, false, no, off
  - absent ou vide : la valeur par défaut de la variable (une valeur vide
    n'est pas un choix : elle ne doit jamais désactiver un contrôle)
  - toute autre valeur : ValueError au premier chargement de la configuration
    (main.py, debug_task.py, watchdog.py, smoke_test.py sortent en «
    Configuration invalide ») — JAMAIS d'écho de la valeur fautive dans le
    message : une variable de réglage peut contenir un secret mal classé.

Les lecteurs runtime (agent_permissions, procgroup, opencode_runner, hardening)
utilisent le même parseur : Config() valide déjà ces variables au démarrage
(SHOW_COMMANDS, dernier lecteur indulgent documenté, a rejoint la validation au
lot 68), le lecteur n'est donc qu'un second rempart fail-closed (tâche refusée
avant l'IA).
"""
from __future__ import annotations

import os
from collections.abc import Mapping

TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})

_BOOL_MESSAGE = (
    "{} : valeur booléenne invalide (valeurs acceptées : 1/true/yes/on ou "
    "0/false/no/off ; absent ou vide = défaut)"
)


def parse_bool(name: str, raw: str | None, default: bool) -> bool:
    """Dialecte canonique : TRUE_VALUES/FALSE_VALUES, casse ignorée.

    Absent ou vide -> default (une valeur vide ne désactive jamais un contrôle).
    Toute autre valeur -> ValueError citant la variable et le dialecte, sans
    jamais répéter la valeur fautive (elle peut être un secret mal classé)."""
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ValueError(_BOOL_MESSAGE.format(name))


def env_bool(name: str, default: bool, environ: Mapping[str, str] | None = None) -> bool:
    """parse_bool sur une variable d'environnement (os.environ par défaut)."""
    source = os.environ if environ is None else environ
    return parse_bool(name, source.get(name), default)


def parse_choice(name: str, raw: str | None, default: str, choices: tuple[str, ...]) -> str:
    """Valeur parmi un ensemble fermé (casse et espaces ignorés).

    Absent ou vide -> default ; valeur hors ensemble -> ValueError citant la
    variable et les choix, sans répéter la valeur fautive."""
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in choices:
        return value
    raise ValueError(
        f"{name} : valeur invalide (valeurs acceptées : {', '.join(choices)} ; absent ou vide = {default})"
    )


def env_choice(
    name: str, default: str, choices: tuple[str, ...], environ: Mapping[str, str] | None = None,
) -> str:
    """parse_choice sur une variable d'environnement (os.environ par défaut)."""
    source = os.environ if environ is None else environ
    return parse_choice(name, source.get(name), default, choices)
