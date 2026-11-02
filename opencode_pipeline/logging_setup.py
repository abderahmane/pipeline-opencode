"""
Configuration centralisée du logging pour tous les points d'entrée
(main.py, watchdog.py) — évite de dupliquer la logique de sélection du format
dans chaque script.

LOG_FORMAT=text (défaut) : format lisible humain, comme avant.
LOG_FORMAT=json : une ligne JSON par entrée de log, pour l'ingestion dans un
outil d'agrégation externe (ELK, Loki, CloudWatch Logs, etc.) sans avoir à
parser du texte libre avec des regex fragiles.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

from .env_flags import env_bool
from .output_redaction import SecretLogFilter


class JsonFormatter(logging.Formatter):
    """Sérialise chaque LogRecord en une ligne JSON (JSON Lines)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "func": record.funcName,
            "line": record.lineno,
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exception"] = record.exc_text
        # Champs additionnels passés via logger.info("...", extra={"foo": "bar"})
        # ne sont pas repris automatiquement par logging — on ne les ajoute
        # pas ici pour rester simple, mais l'accès à `record.__dict__` reste
        # possible si besoin d'étendre plus tard.
        return json.dumps(payload, ensure_ascii=False)


_TEXT_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def configure_logging(default_level: str = "INFO") -> str:
    """Configure le logger racine selon LOG_LEVEL/LOG_FORMAT (variables d'env).

    Retourne le nom du niveau effectivement appliqué (utile pour le logger au
    log de démarrage "Config chargée..." sans relire la variable d'env deux fois).

    Idempotent : si appelée plusieurs fois (ne devrait pas arriver en usage
    normal, mais utile en tests), remplace le handler précédent plutôt que
    d'empiler des handlers dupliqués.
    """
    # DEV_MODE : DEBUG par défaut ; une LOG_LEVEL explicite garde la priorité.
    if not os.environ.get("LOG_LEVEL", "").strip() and env_bool("DEV_MODE", False):
        default_level = "DEBUG"
    level_name = (os.environ.get("LOG_LEVEL", "").strip() or default_level).upper()
    level = getattr(logging, level_name, logging.INFO)
    log_format = os.environ.get("LOG_FORMAT", "text").strip().lower()

    handler = logging.StreamHandler()
    handler.addFilter(SecretLogFilter())
    if log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter(_TEXT_FORMAT))

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()
    root.addHandler(handler)
    # Les bibliothèques réseau en DEBUG noient le journal (une ligne par connexion) sans rien apprendre.
    for noisy in ("urllib3", "urllib3.connectionpool"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))

    return level_name
