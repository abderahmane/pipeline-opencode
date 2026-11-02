"""Mode développement (DEV_MODE) : tout voir dans les logs pour déboguer vite.

DEV_MODE=true (ou 1/yes/on) a pour effet, sans changer le comportement fonctionnel :
- niveau de log DEBUG par défaut (une LOG_LEVEL explicite l'emporte) ;
- chaque commande exécutée est affichée (comme SHOW_COMMANDS=true) ;
- chaque prompt envoyé à l'IA est écrit EN ENTIER dans les logs du pipeline, après
  masquage des secrets (directives ECC, prompt de tâche, prompt de correction) ;
- le service agent affiche la commande complète et, à chaque battement de 30 s, les
  derniers caractères de la sortie de l'IA : on voit ce qu'elle est en train de faire.

Rien n'est affiché en clair qui ne le serait pas déjà : tout texte passe par
git_ops.redact_text avant d'être écrit. Ne l'activez pas sur une instance partagée :
les prompts viennent des issues et peuvent contenir des informations internes.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from . import env_flags

logger = logging.getLogger(__name__)

DEV_ENV = "DEV_MODE"
PROMPT_MAX_ENV = "DEV_PROMPT_MAX_CHARS"
DEFAULT_PROMPT_MAX = 20000


def enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True si DEV_MODE est actif (parseur booléen strict commun à tout le pipeline)."""
    return env_flags.env_bool(DEV_ENV, False, environ)


def _prompt_limit(environ: Mapping[str, str] | None = None) -> int:
    source = os.environ if environ is None else environ
    try:
        value = int(source.get(PROMPT_MAX_ENV, "") or DEFAULT_PROMPT_MAX)
    except ValueError:
        return DEFAULT_PROMPT_MAX
    return value if value > 0 else DEFAULT_PROMPT_MAX


def redacted(text: str) -> str:
    """Texte débarrassé des secrets connus (import tardif : git_ops importe hardening)."""
    from .git_ops import redact_text
    return redact_text(text)


def log_prompt(label: str, prompt: str, *, log: logging.Logger | None = None) -> None:
    """DEV_MODE : écrit le prompt complet (masqué, borné par DEV_PROMPT_MAX_CHARS) dans les logs."""
    if not enabled():
        return
    text = redacted(prompt)
    limit = _prompt_limit()
    if len(text) > limit:
        text = text[:limit] + f"\n…(tronqué : {len(prompt)} caractères au total, DEV_PROMPT_MAX_CHARS={limit})"
    (log or logger).info(
        "[DEV] Prompt %s (%d caractères) :\n----- début du prompt -----\n%s\n----- fin du prompt -----",
        label, len(prompt), text,
    )


def log_step(message: str, *args: object, log: logging.Logger | None = None) -> None:
    """DEV_MODE : une ligne « ce qu'on est en train de faire » (préfixe [DEV])."""
    if enabled():
        (log or logger).info("[DEV] " + message, *args)
