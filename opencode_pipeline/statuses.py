"""Libellés de statut des issues GitLab, paramétrables par variables d'environnement.

Le pipeline lit et écrit quatre statuts. Par défaut ce sont les labels historiques ; chacun peut être
remplacé dans le `.env` (ex. `STATUS_LABEL_TODO=statut::a_faire`) :

    STATUS_LABEL_TODO         status::todo         issues à traiter (seules celles-ci sont lancées)
    STATUS_LABEL_IN_PROGRESS  status::in_progress  tâche en cours
    STATUS_LABEL_TO_TEST      status::to_test      MR ouverte, en attente de relecture
    STATUS_LABEL_ERROR        status::error        tâche en échec (un humain doit intervenir)

Les autres labels (backlog, done…) ne sont jamais lus ni posés par le pipeline : ils restent libres.
Un libellé invalide (vide, virgule, doublon…) fait échouer le démarrage avec un message clair, car une
faute ici ferait lire ou poser le mauvais label.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

# (champ, variable d'environnement, valeur par défaut)
_SPEC = (
    ("todo", "STATUS_LABEL_TODO", "status::todo"),
    ("in_progress", "STATUS_LABEL_IN_PROGRESS", "status::in_progress"),
    ("to_test", "STATUS_LABEL_TO_TEST", "status::to_test"),
    ("error", "STATUS_LABEL_ERROR", "status::error"),
)
_MAX_LEN = 255


class StatusLabelError(ValueError):
    """Libellé de statut invalide dans l'environnement."""


@dataclass(frozen=True)
class StatusLabels:
    todo: str
    in_progress: str
    to_test: str
    error: str

    @property
    def all(self) -> tuple[str, ...]:
        return (self.todo, self.in_progress, self.to_test, self.error)

    @property
    def scopes(self) -> tuple[str, ...]:
        """Préfixes « scope:: » des libellés (« status:: » par défaut)."""
        return tuple(sorted({label.split("::", 1)[0] + "::" for label in self.all if "::" in label}))

    def is_status(self, label: str) -> bool:
        """Vrai pour un des quatre libellés, ou tout label de la même famille (même scope)."""
        return label in self.all or (bool(self.scopes) and label.startswith(self.scopes))


def _check(var: str, value: str) -> str:
    value = value.strip()
    if not value:
        raise StatusLabelError(f"{var} est vide : donne un libellé de label GitLab (ex. status::todo)")
    if len(value) > _MAX_LEN:
        raise StatusLabelError(f"{var} dépasse {_MAX_LEN} caractères")
    if "," in value:
        raise StatusLabelError(f"{var}={value!r} : la virgule est interdite (GitLab sépare les labels par des virgules)")
    if any(ord(ch) < 32 for ch in value):
        raise StatusLabelError(f"{var} contient un caractère de contrôle")
    return value


def load(env: Mapping[str, str] | None = None) -> StatusLabels:
    """Construit les libellés depuis `env` (défaut : os.environ). Lève StatusLabelError si invalide."""
    source = os.environ if env is None else env
    values = {name: _check(var, source.get(var) or default) for name, var, default in _SPEC}
    seen: dict[str, str] = {}
    for name, var, _ in _SPEC:
        key = values[name].lower()  # GitLab ignore la casse des labels
        if key in seen:
            raise StatusLabelError(f"{var} et {seen[key]} portent le même libellé ({values[name]!r})")
        seen[key] = var
    return StatusLabels(**values)


LABELS = load()
TODO = LABELS.todo
IN_PROGRESS = LABELS.in_progress
TO_TEST = LABELS.to_test
ERROR = LABELS.error
# Statuts qu'une tâche peut quitter pour passer en erreur.
ERROR_FROM = [TODO, IN_PROGRESS, TO_TEST]


_DEFAULT_TEXT_RE = re.compile(r"status::(todo|in_progress|to_test|error)(?![A-Za-z0-9_])")


def localize(text: str, labels: StatusLabels | None = None) -> str:
    """Remplace dans un message les libellés par défaut (`status::todo`…) par ceux configurés.

    Les notes et alertes du pipeline sont écrites avec les libellés historiques ; ce point unique les
    adapte avant envoi (GitLab, Telegram). Sans personnalisation, le texte est rendu tel quel."""
    cible = labels or LABELS
    table = {"todo": cible.todo, "in_progress": cible.in_progress, "to_test": cible.to_test, "error": cible.error}
    if all(f"status::{key}" == value for key, value in table.items()):
        return text
    return _DEFAULT_TEXT_RE.sub(lambda m: table[m.group(1)], text)
