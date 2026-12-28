"""Client Telegram minimal — équivalent des nodes n8n "Notifier * (Telegram)".

Lot 42 — politique de notification (point 9) : éviter les doublons quand c'est
détectable, SANS promettre une livraison « exactement une fois » que le canal ne
garantit pas :
- connexion jamais établie (ConnectTimeout) : Telegram n'a rien reçu — un seul
  renvoi, sans risque de doublon ;
- réponse perdue après envoi possible (ReadTimeout) : JAMAIS de renvoi — le
  message a pu partir, dupliquer serait pire que perdre ;
- HTTP 429 : la temporisation demandée par Telegram (`parameters.retry_after`)
  est respectée puis le message est envoyé une fois (il n'a PAS été livré) ;
- HTTP 400 : message refusé en Markdown — renvoyé sans mise en forme (jamais
  livré non plus).
Tout autre échec réseau : une seule tentative, notification possiblement perdue,
jamais dupliquée. Aucune promesse exactly-once : le récapitulatif de fin de run
fait foi."""
from __future__ import annotations

import logging
import re
import time
from typing import Any

import requests

from opencode_pipeline.operational_limits import setting

from . import statuses
from .git_ops import redact_text

logger = logging.getLogger(__name__)

# Format des tokens de bot Telegram dans une URL d'API : /bot<id>:<secret>/...
_BOT_TOKEN_IN_URL_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")

# Lot 42 : plafond de la temporisation demandée par Telegram (parameters.retry_after).
_RETRY_AFTER_MAX_SEC = setting('telegram_client.retry_after_max_sec', 30.0)

# Lot 75 : plafond de TAILLE d'un message Telegram (API Bot sendMessage) : au-delà
# de 4096 caractères, l'API refuse le message en bloc (HTTP 400 « message is too
# long ») — le repli sans mise en forme ne change rien à la taille, la notification
# était donc PERDUE. Les messages trop longs sont désormais découpés en plusieurs
# messages consécutifs, chacun sous le plafond.
_TELEGRAM_MAX_CHARS = 4096

# Markdown legacy : les entités (*bold*, _italique_, `code`) doivent être appariées, sinon
# Telegram refuse TOUT le message (HTTP 400 « can't parse entities »). Cas réel (run #19) :
# une URL de MR GitLab contient toujours « merge_requests » — le `_` hors code span ouvre
# une entité italique jamais fermée. Ces motifs approximent le parseur de Telegram pour
# DÉTECTER à l'avance un message qui serait refusé : les paires connues sont retirées
# (code spans d'abord, puis liens [texte](url) dont la cible n'est pas scannée pour les
# entités), puis on exige un nombre PAIR de *, _ et ` restants. Faux négatif possible
# (message compté « équilibré » mais invalide) : le repli HTTP 400 existe toujours ;
# faux positif possible : l'envoi part sans mise en forme au lieu d'être refusé — dans les
# deux cas la notification est livrée, simplement parfois sans gras.
_MD_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)")
_MD_ENTITY_CHAR_RE = re.compile(r"[*_`]")


def markdown_unbalanced(text: str) -> bool:
    """True si le texte contient vraisemblablement une entité Markdown legacy non fermée
    (comptage impair de *, _ ou ` hors code spans et hors cibles de liens) — Telegram
    refuserait alors tout le message en parse_mode=Markdown."""
    without_code = _MD_CODE_SPAN_RE.sub("", text)
    without_links = _MD_LINK_RE.sub("", without_code)
    counts = _MD_ENTITY_CHAR_RE.findall(without_links)
    return bool(counts.count("*") % 2 or counts.count("_") % 2 or counts.count("`") % 2)


def decoupe_message(text: str, plafond: int = _TELEGRAM_MAX_CHARS) -> list[str]:
    """Découpe un message en morceaux de plafond caractères maximum (lot 75).

    La coupe a lieu de préférence sur une fin de ligne (le retour à la ligne
    reste dans le morceau), à défaut sur une espace, sinon coupe sèche — un
    message lisible vaut mieux qu'un mot tronqué au milieu. Un texte sous le
    plafond n'est pas copié (liste d'un seul élément, texte inchangé). Chaque
    morceau est envoyé tel quel : le découpage ne réécrit rien."""
    if len(text) <= plafond:
        return [text]
    morceaux: list[str] = []
    reste = text
    while reste:
        if len(reste) <= plafond:
            morceaux.append(reste)
            break
        coupe = reste.rfind("\n", 0, plafond + 1)
        if coupe > 0:
            coupe += 1   # le retour à la ligne reste dans le morceau courant
        else:
            coupe = reste.rfind(" ", 0, plafond + 1)
            if coupe > 0:
                coupe += 1   # l'espace reste dans le morceau courant
            else:
                coupe = plafond   # ligne plus longue que le plafond : coupe sèche
        morceaux.append(reste[:coupe])
        reste = reste[coupe:]
    return morceaux


def telegram_retry_after(resp: requests.Response, *, cap: float = _RETRY_AFTER_MAX_SEC) -> float:
    """Temporisation demandée par Telegram sur un 429 (corps `parameters.retry_after`,
    secondes). Valeur invalide ou absente → repli prudent de 5 s. Toujours plafonnée."""
    asked: Any = None
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            parameters = payload.get("parameters")
            if isinstance(parameters, dict):
                asked = parameters.get("retry_after")
    except (ValueError, AttributeError):
        asked = None
    try:
        value = float(asked)
    except (TypeError, ValueError):
        value = 5.0
    if value != value or value < 0:
        value = 5.0
    return min(value, cap)


def redact_token(text: str, token: str = "") -> str:
    """Masque le token du bot dans un texte destiné aux logs/à l'affichage.

    Les exceptions de `requests` embarquent l'URL complète de la requête, donc
    le token (`/bot<TOKEN>/sendMessage`) : sans ce masquage, une simple erreur
    réseau l'écrirait en clair dans les logs.
    """
    if token:
        text = text.replace(token, "***")
    return _BOT_TOKEN_IN_URL_RE.sub("bot***", text)


class TelegramClient:
    def __init__(
        self,
        bot_token: str,
        timeout: int = 15,
        dry_run: bool = False,
        max_messages_per_run: int | None = 5,
    ) -> None:
        self.bot_token = bot_token
        self.timeout = timeout
        self.dry_run = dry_run
        # Rate-limit "notification fatigue" : au-delà de ce nombre de messages
        # envoyés par cette instance (donc par run, puisqu'une nouvelle
        # instance est créée à chaque run_pipeline), les messages suivants
        # sont supprimés (juste loggués localement) — sauf ceux envoyés avec
        # bypass_rate_limit=True (le récap final de run, qui doit toujours
        # passer puisqu'il résume justement tout ce qui a été supprimé).
        # None = pas de limite.
        self.max_messages_per_run = max_messages_per_run
        self._sent_count = 0
        self._suppressed_count = 0

    @property
    def suppressed_count(self) -> int:
        """Nombre de messages supprimés par le rate-limit sur cette instance (ce run)."""
        return self._suppressed_count

    def send_message(
        self, chat_id: str, text: str, parse_mode: str | None = "Markdown", bypass_rate_limit: bool = False
    ) -> bool:
        """Retourne True seulement si Telegram a confirmé la livraison (HTTP 2xx).

        False sinon : dry-run, token ou chat absent, message supprimé par le rate-limit,
        ou échec d'envoi. Un appelant qui doit savoir si l'alerte est partie (watchdog)
        se fie à cette valeur."""
        text = redact_text(redact_token(statuses.localize(text), self.bot_token))
        if self.dry_run:
            logger.info("[DRY RUN] Telegram → %s: %s", chat_id, text[:200].replace("\n", " "))
            return False
        if not self.bot_token:
            logger.warning("TELEGRAM_BOT_TOKEN absent — notification ignorée : %s", text[:80])
            return False
        if not chat_id:
            logger.warning("TELEGRAM_CHAT_ID absent — notification ignorée : %s", text[:80])
            return False

        if not bypass_rate_limit and self._is_rate_limited():
            self._suppressed_count += 1
            logger.warning(
                "[Telegram] Message supprimé par rate-limit (%d/%d atteints, %d supprimé(s) au total) : %s",
                self.max_messages_per_run, self.max_messages_per_run, self._suppressed_count, text[:80],
            )
            if self._suppressed_count == 1:
                # Un seul avertissement, la première fois que le seuil est franchi —
                # pas un par message supprimé (ce serait justement le spam qu'on évite).
                self._do_send(
                    chat_id,
                    f"⚠️ *Rate-limit Telegram atteint* ({self.max_messages_per_run} messages ce run) — "
                    "les notifications suivantes de ce run sont regroupées silencieusement, "
                    "le récap de fin de run les résumera toutes.",
                    parse_mode,
                )
            return False

        return self._do_send(chat_id, text, parse_mode)

    def _is_rate_limited(self) -> bool:
        return self.max_messages_per_run is not None and self._sent_count >= self.max_messages_per_run

    def _post(self, url: str, chat_id: str, text: str, parse_mode: str | None) -> requests.Response:
        payload = {"chat_id": chat_id, "text": text}
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return requests.post(url, json=payload, timeout=self.timeout)

    def _do_send(self, chat_id: str, text: str, parse_mode: str | None, _resends_left: int = 1) -> bool:
        """Envoie le texte, DÉCOUPÉ en autant de messages Telegram que nécessaire
        (lot 75 : un message de plus de 4096 caractères était refusé en bloc par
        l'API et la notification était perdue — le repli sans mise en forme ne
        change rien à la taille). Chaque morceau passe par _envoi_unitaire avec
        sa propre gestion des échecs ; le retour est True seulement si TOUS les
        morceaux sont confirmés livrés (contrat inchangé, honnête sur une
        livraison partielle). Chaque morceau livré compte pour le rate-limit : ce
        sont de vrais messages Telegram."""
        morceaux = decoupe_message(text)
        if len(morceaux) > 1:
            logger.info(
                "[Telegram] Message de %d caractères — envoi en %d message(s) Telegram "
                "(plafond API : %d caractères)",
                len(text), len(morceaux), _TELEGRAM_MAX_CHARS,
            )
        ok = True
        for numero, morceau in enumerate(morceaux, 1):
            livre = self._envoi_unitaire(chat_id, morceau, parse_mode, _resends_left)
            if not livre and len(morceaux) > 1:
                logger.error(
                    "[Telegram] Morceau %d/%d non confirmé — la notification est partiellement "
                    "livrée (les morceaux suivants restent tentés)", numero, len(morceaux),
                )
            ok = ok and livre
        return ok

    def _envoi_unitaire(self, chat_id: str, text: str, parse_mode: str | None,
                        _resends_left: int = 1) -> bool:
        """UN message Telegram (un seul appel API), politique lot 42 inchangée :
        400 Markdown → renvoi sans mise en forme ; connexion jamais établie →
        un seul renvoi ; réponse perdue → jamais de renvoi ; 429 → temporisation
        puis un seul renvoi."""
        text = redact_text(redact_token(text, self.bot_token))
        if parse_mode == "Markdown" and markdown_unbalanced(text):
            # Message qui serait refusé en bloc par Telegram (entité non fermée, ex :
            # underscore d'une URL de MR injectée hors code span) : envoi direct sans
            # mise en forme plutôt que requête vouée au 400. Le texte est inchangé,
            # donc le repli reste lisible — seuls le gras/italique/mono sont perdus.
            logger.info("[Telegram] Markdown vraisemblablement invalide (entité non appariée) — envoi sans mise en forme")
            parse_mode = None
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        logger.info("[Telegram] Envoi vers %s : %s", chat_id, text[:150].replace("\n", " "))
        try:
            resp = self._post(url, chat_id, text, parse_mode)
            if resp.status_code == 400 and parse_mode:
                # Du texte brut (sortie d'erreur avec _, *, `...) est souvent du Markdown invalide :
                # Telegram refuse alors TOUT le message. On le renvoie sans mise en forme
                # plutôt que de perdre la notification (400 = jamais livré : pas de doublon).
                logger.warning(
                    "[Telegram] HTTP 400 en %s (%s) — nouvel envoi sans mise en forme",
                    parse_mode, resp.text[:200],
                )
                resp = self._post(url, chat_id, text, None)
        except requests.ConnectTimeout:
            # Lot 42 : connexion jamais établie — Telegram n'a rien reçu, un seul
            # renvoi est sûr (aucun doublon possible).
            if _resends_left:
                logger.warning("[Telegram] Connexion jamais établie — renvoi unique (sans risque de doublon)")
                return self._envoi_unitaire(chat_id, text, parse_mode, _resends_left=0)
            logger.error("[Telegram] Connexion impossible après renvoi — notification perdue (canal sans garantie)")
            return False
        except requests.ReadTimeout:
            # Lot 42 : réponse perdue alors que le message a PU partir — JAMAIS de
            # renvoi aveugle (dupliquer serait pire que perdre ; le canal ne permet
            # pas de distinguer). Politique : au plus une livraison par intention.
            logger.error("[Telegram] Réponse perdue après envoi possible — pas de renvoi (éviter un doublon)")
            return False
        except requests.RequestException as exc:
            logger.error("[Telegram] Erreur réseau : %s", redact_token(str(exc), self.bot_token))
            return False
        if resp.status_code == 429 and _resends_left:
            # Limite de débit de Telegram : la requête n'a PAS été livrée. Respecter
            # la temporisation demandée par le serveur puis envoyer une seule fois.
            wait = telegram_retry_after(resp)
            logger.warning("[Telegram] HTTP 429 — temporisation demandée par le serveur (%.0fs), "
                           "nouvel envoi unique après attente", wait)
            time.sleep(wait)
            return self._envoi_unitaire(chat_id, text, parse_mode, _resends_left=0)
        if resp.ok:
            # Seuls les messages réellement livrés comptent pour le rate-limit.
            self._sent_count += 1
            logger.debug("[Telegram] Message envoyé avec succès (HTTP %s)", resp.status_code)
            return True
        logger.error("[Telegram] Échec envoi (HTTP %s) : %s", resp.status_code, resp.text[:300])
        return False
