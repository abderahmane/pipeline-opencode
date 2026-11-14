"""Notifications best-effort : Telegram + Slack + e-mail HTTPS (Resend).

Les canaux sont indépendants. Aucun appel réseau en dry-run et aucun secret dans
les logs. L'e-mail passe par HTTPS : le réseau Docker interne interdit SMTP.
"""
from __future__ import annotations

import logging
from html import escape
from typing import Any
from urllib.parse import urlsplit

import requests

from . import statuses
from .output_redaction import redact_known

logger = logging.getLogger(__name__)
_MAX_TEXT = 16000


class NotificationFanout:
    """Surface compatible TelegramClient utilisée par le pipeline et run_state.

    La valeur de retour vaut True si au moins un canal a confirmé la réception.
    Le comptage Telegram reste indépendant des autres canaux.
    """

    def __init__(
        self,
        telegram: Any,
        *,
        slack_webhook_url: str = "",
        resend_api_key: str = "",
        email_from: str = "",
        email_to: tuple[str, ...] | list[str] = (),
        dry_run: bool = False,
        max_messages_per_run: int | None = 5,
    ) -> None:
        self.telegram = telegram
        self.slack_webhook_url = slack_webhook_url
        self.resend_api_key = resend_api_key
        self.email_from = email_from
        self.email_to = list(email_to)
        self.dry_run = dry_run
        self.max_messages_per_run = max_messages_per_run
        self._sent_extras = 0

    @property
    def suppressed_count(self) -> int:
        return int(getattr(self.telegram, "suppressed_count", 0))

    def _post_slack(self, text: str) -> bool:
        # L'URL contient une capacité secrète : ne jamais l'imprimer ni suivre
        # une redirection susceptible de transmettre le contenu à un autre site.
        try:
            parsed = urlsplit(self.slack_webhook_url)
            port = parsed.port
        except ValueError:
            logger.warning("[Slack] Port de webhook invalide")
            return False
        if (parsed.scheme != "https" or parsed.hostname != "hooks.slack.com"
                or parsed.username or parsed.password or port
                or parsed.query or parsed.fragment
                or not parsed.path.startswith("/services/")
                or len(parsed.path) <= len("/services/")):
            logger.warning("[Slack] URL webhook non autorisée (HTTPS hooks.slack.com requis)")
            return False
        try:
            response = requests.post(self.slack_webhook_url, json={"text": text},
                                     timeout=10, allow_redirects=False)
            ok = response.status_code == 200 and response.text.strip() == "ok"
            if not ok:
                logger.warning("[Slack] Envoi refusé (HTTP %s)", response.status_code)
            return ok
        except requests.RequestException as exc:
            logger.warning("[Slack] Échec réseau (%s)", type(exc).__name__)
            return False

    def _post_email(self, text: str) -> bool:
        if not (self.resend_api_key and self.email_from and self.email_to):
            logger.warning("[E-mail] Configuration incomplète (RESEND_API_KEY/EMAIL_FROM/EMAIL_TO)")
            return False
        # Protection contre les caractères de contrôle dans les en-têtes et les
        # adresses mal formées. Resend reçoit du JSON, pas une requête SMTP.
        addresses = [self.email_from, *self.email_to]
        if (len(self.email_to) > 10 or any(not v or "@" not in v or
                any(ch in v for ch in "\r\n\x00") for v in addresses)):
            logger.warning("[E-mail] Adresses de notification invalides")
            return False
        try:
            response = requests.post(
                "https://api.resend.com/emails",
                json={"from": self.email_from, "to": self.email_to,
                      "subject": "OpenCode Pipeline — notification", "text": text},
                headers={"Authorization": f"Bearer {self.resend_api_key}",
                         "Content-Type": "application/json"},
                timeout=10, allow_redirects=False,
            )
            ok = response.status_code == 200 or response.status_code == 201
            if not ok:
                logger.warning("[E-mail] Envoi refusé (HTTP %s)", response.status_code)
            return ok
        except requests.RequestException as exc:
            logger.warning("[E-mail] Échec réseau (%s)", type(exc).__name__)
            return False

    def send_message(
        self, chat_id: str, text: str, parse_mode: str | None = "Markdown",
        bypass_rate_limit: bool = False,
    ) -> bool:
        # Conserver la sémantique Telegram existante et son propre rate-limit.
        # Un canal en panne ne doit jamais empêcher les autres : toute exception Telegram est isolée.
        try:
            sent = bool(self.telegram.send_message(chat_id, text, parse_mode=parse_mode,
                                                    bypass_rate_limit=bypass_rate_limit))
        except Exception as exc:
            logger.warning("[Telegram] Échec inattendu (%s)", type(exc).__name__)
            sent = False
        if not (self.slack_webhook_url or self.resend_api_key or self.email_from or self.email_to):
            return sent
        if self.dry_run:
            logger.info("[DRY RUN] Notifications Slack / e-mail simulées")
            return sent
        if (not bypass_rate_limit and self.max_messages_per_run is not None
                and self.max_messages_per_run > 0 and
                self._sent_extras >= self.max_messages_per_run):
            logger.info("[Notifications] Plafond Slack / e-mail atteint pour ce run")
            return sent
        if not bypass_rate_limit:
            self._sent_extras += 1
        # La donnée de tâche peut être non fiable ; masquer les valeurs secrètes
        # connues avant toute transmission aux canaux supplémentaires.
        try:
            # Telegram localise déjà les statuts dans son client ; les autres
            # canaux doivent recevoir exactement les mêmes libellés configurés.
            clean = redact_known(statuses.localize(text))
        except (ValueError, UnicodeError):
            logger.warning("[Notifications] Filtrage des secrets indisponible : envoi annulé")
            return sent
        if len(clean) > _MAX_TEXT:
            clean = clean[:_MAX_TEXT - 28] + "\n[notification tronquée]"
        if self.slack_webhook_url:
            # Slack interprète <!channel>, <@U...>, <liens> comme du mrkdwn.
            # Échapper le contenu (y compris les titres d'issues non fiables)
            # pour éviter les mentions massives. L'e-mail reste du texte brut.
            slack_text = escape(clean, quote=False)
            if len(slack_text) > _MAX_TEXT:
                slack_text = slack_text[:_MAX_TEXT - 28] + "\n[notification tronquée]"
            sent = self._post_slack(slack_text) or sent
        if self.resend_api_key or self.email_from or self.email_to:
            sent = self._post_email(clean) or sent
        return sent
