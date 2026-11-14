"""Filtrage de valeurs connues avant stockage : octets et frontières de blocs.
Ne remplace pas l'isolation : secrets inconnus/encodés/fichiers/screenshots non couverts.
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping

MIN_SECRET_BYTES = 8
MAX_SECRET_BYTES = 65536
MAX_SECRET_VALUES = 256
MAX_SECRET_TOTAL_BYTES = 1024 * 1024
# Lot 73 : la famille AUTH rejoint la redaction (constat opérateur : NPM_CONFIG__AUTH
# revenait en clair dans les réponses). Bordures imposées pour ne pas masquer AUTHOR,
# OAUTH... : le nom doit être exactement « AUTH » entre séparateurs ou en bout.
_SECRET_NAME = re.compile(
    r"(?:TOKEN|PASSWORD|SECRET|API_KEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL|(?:^|_)AUTH(?=$|_))", re.I)
_VALUE_NAMES = {
    "AWS_SECRET_ACCESS_KEY", "AZURE_CLIENT_SECRET", "GOOGLE_API_KEY",
    "SLACK_WEBHOOK_URL",
    # Lot 73 : URL de proxy (identifiants éventuels compris) — jamais en clair dans
    # les sorties, même quand le nom ne ressemble pas à un secret.
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
}
# Lot 73 : motif GÉNÉRIQUE des URL à identifiants (scheme://user:pass@host) — couvre
# les credentials qui ne viennent PAS de l'environnement du pipeline (imprimés par un
# outil, un .npmrc, un message d'erreur npm/mvn). Schémas réseau seulement : un e-mail
# (mailto:) ou un nom suivi d'une arobase dans du texte ordinaire n'est pas masqué.
_CRED_URL_BYTES_RE = re.compile(
    rb"\b((?:https?|ftps?|ssh|git))://[^\s/<>@:\"']+(?::[^\s/<>@:\"']+)?@")
# Noms de réglages contenant TOKEN/SECRET, mais dont la valeur n'est pas un secret.
# Garder aligné avec hardening.SUSPECT_ENV_EXEMPT (import impossible ici : cycle).
_NOT_SECRET = {"SECRET_SCAN_ENABLED", "SECRET_SCAN_BLOCKING", "SECRET_SCAN_TIMEOUT_SEC",
               "GITLAB_TOKEN_FILE", "PIPELINE_GIT_ALLOWED_KEYS", "MAX_TOKENS", "TOKEN_LIMIT"}


def known_values(*environments: Mapping[str, str]) -> tuple[bytes, ...]:
    """Instantané local uniquement ; ne jamais sérialiser/transmettre cette liste."""
    values = set()
    for env in environments:
        for key, text in env.items():
            if key in _NOT_SECRET or not (_SECRET_NAME.search(key) or key in _VALUE_NAMES):
                continue
            value = text.encode("utf-8")
            if len(value) < MIN_SECRET_BYTES:
                continue
            if len(value) > MAX_SECRET_BYTES:
                raise ValueError("secret connu au-delà de la taille de filtrage")
            values.add(value)
    if len(values) > MAX_SECRET_VALUES or sum(map(len, values)) > MAX_SECRET_TOTAL_BYTES:
        raise ValueError("trop de valeurs secrètes à filtrer")
    return tuple(sorted(values, key=lambda v: (-len(v), v)))


class SecretStream:
    """Retient au plus max_secret-1 octets pour reconnaître un secret coupé.
    Traitement binaire, y compris UTF-8 fragmenté ; finish() masque le dernier bloc.
    L'instantané demeure valable même si l'environnement change pendant la commande.
    """
    def __init__(self, *environments: Mapping[str, str]) -> None:
        values = known_values(*(environments or (os.environ,)))
        self.keep = max((len(v) - 1 for v in values), default=0)
        self.pattern = re.compile(b"|".join(re.escape(v) for v in values)) if values else None
        self.pending = b""

    def feed(self, data: bytes, *, final: bool = False) -> bytes:
        buffer = self.pending + data
        boundary = len(buffer) if final else max(0, len(buffer) - self.keep)
        # Ne pas couper un match déjà complet à la frontière de sortie.
        if self.pattern is not None:
            for match in self.pattern.finditer(buffer):
                if match.start() < boundary < match.end():
                    boundary = match.end()
        # Lot 73 : même discipline pour les URL à identifiants (motif générique).
        for match in _CRED_URL_BYTES_RE.finditer(buffer):
            if match.start() < boundary < match.end():
                boundary = match.end()
        self.pending = buffer[boundary:]
        out = buffer[:boundary]
        if self.pattern is not None:
            out = self.pattern.sub(b"***", out)
        return _CRED_URL_BYTES_RE.sub(rb"\1://***@", out)

    def finish(self) -> bytes:
        return self.feed(b"", final=True)


def redact_known(text: str, *environments: Mapping[str, str]) -> str:
    stream = SecretStream(*(environments or (os.environ,)))
    return stream.feed(text.encode("utf-8"), final=True).decode("utf-8", "replace")


class SecretLogFilter(logging.Filter):
    """Défense de sortie sur les handlers ; masque aussi traceback/stack."""
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact_known(record.getMessage())
            record.args = ()
            if record.exc_info:
                record.exc_text = redact_known(logging.Formatter().formatException(record.exc_info))
                record.exc_info = None
            if record.exc_text:
                record.exc_text = redact_known(record.exc_text)
            if record.stack_info:
                record.stack_info = redact_known(record.stack_info)
        except (ValueError, UnicodeError):
            record.msg = "[message supprimé : filtre de secrets indisponible]"
            record.args = ()
            record.exc_info = None
            record.exc_text = None
            record.stack_info = None
        return True
