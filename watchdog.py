#!/usr/bin/env python3
"""
Dead man's switch — à lancer par SON PROPRE cron, séparé de celui du pipeline.

Vérifie qu'un run a acquis le verrou récemment (heartbeat écrit par
pipeline.run_pipeline() APRÈS acquisition, pas sur une invocation refusée).
S'il est absent ou trop vieux, alerte sur les canaux configurés (Telegram,
Slack et e-mail) : le cron/conteneur peut
être arrêté, ou un run bloqué peut empêcher les suivants de démarrer.
Régler HEARTBEAT_MAX_AGE_SEC au-dessus de la durée maximale du run et de
l'intervalle cron pour éviter les fausses alertes. Ce signal ne prouve pas
le succès du run.

Ce script ne dépend pas du moteur de pipeline : il partage uniquement les
clients de notification et Config, pour rester utilisable indépendamment.

Rate-limiting : la panne peut durer des heures pendant qu'un cron toutes les
15 min continue de checker — sans garde-fou, ça enverrait une alerte
identique toutes les 15 min. Un fichier d'état persisté (indépendant du
heartbeat) retient l'horodatage de la dernière alerte envoyée et n'en
renvoie une nouvelle qu'après watchdog_alert_cooldown_sec (1h par défaut).
Au retour à la normale, un message de rétablissement est envoyé une fois et
l'état est effacé.

Usage :
  python3 watchdog.py            # vérifie une fois, alerte si nécessaire
  python3 watchdog.py --quiet    # comme ci-dessus, mais rien sur stdout si OK
                                  # (pratique pour un cron qui ne doit logguer
                                  # que les anomalies)

Exit code : 0 si le heartbeat est frais (ou si un problème structurel comme
aucun canal configuré t'invite à vérifier ta config), 1 si une alerte a été
déclenchée. Permet aussi de surveiller ce script lui-même via le cron/systemd
(un exit != 0 peut lui-même remonter dans les logs système).

Exemple de crontab (à ajouter EN PLUS de celle du pipeline, pas à la place) :
  */15 * * * * cd /opt/opencode_pipeline && python3 watchdog.py --quiet >> /var/log/opencode-watchdog.log 2>&1
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from opencode_pipeline.config import Config
from opencode_pipeline.hardening import write_state_file
from opencode_pipeline.logging_setup import configure_logging
from opencode_pipeline.notification_client import NotificationFanout
from opencode_pipeline.telegram_client import TelegramClient
from opencode_pipeline.timeutil import parse_utc


def check_heartbeat(config: Config) -> tuple[bool, str]:
    """Retourne (en_bonne_santé, message). en_bonne_santé=False déclenche une alerte."""
    if not config.heartbeat_file.exists():
        return False, (
            f"Aucun heartbeat trouvé ({config.heartbeat_file}) — le pipeline "
            "n'a peut-être jamais tourné, ou le volume de données n'est pas monté."
        )

    try:
        content = config.heartbeat_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return False, f"Heartbeat illisible ou corrompu ({config.heartbeat_file}) : {exc}"
    last_run = parse_utc(content)
    if last_run is None:
        return False, f"Heartbeat illisible ou corrompu ({config.heartbeat_file}) : {content[:80]!r}"

    age = dt.datetime.now(dt.UTC) - last_run
    age_sec = age.total_seconds()

    if age_sec > config.heartbeat_max_age_sec:
        return False, (
            f"Dernier run il y a {age_sec / 60:.0f} min "
            f"(seuil d'alerte : {config.heartbeat_max_age_sec / 60:.0f} min) — "
            "aucun nouveau run n'a acquis le verrou. Vérifie le cron/conteneur et un éventuel run bloqué."
        )

    return True, f"Dernier run il y a {age_sec / 60:.0f} min — OK"


def _alert_state_file(config: Config) -> Path:
    return config.data_dir / ".watchdog-last-alert"


def _should_send_alert(config: Config) -> bool:
    """True si aucune alerte n'a encore été envoyée pour cette panne, ou si le
    cooldown depuis la dernière est écoulé."""
    state_file = _alert_state_file(config)
    if not state_file.exists():
        return True
    try:
        last_alert = parse_utc(state_file.read_text(encoding="utf-8"))
    except OSError:
        last_alert = None
    if last_alert is None:
        return True  # état illisible ou corrompu : on considère qu'il faut alerter, au cas où
    elapsed = (dt.datetime.now(dt.UTC) - last_alert).total_seconds()
    return elapsed >= config.watchdog_alert_cooldown_sec


def _record_alert_sent(config: Config) -> None:
    state_file = _alert_state_file(config)
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        # Lot 29 (R3) : écriture durcie (O_NOFOLLOW/0600), même motif que le
        # heartbeat et les issues rejetées — le marqueur vit dans DATA_DIR.
        write_state_file(state_file, dt.datetime.now(dt.UTC).isoformat())
    except OSError:
        pass  # best-effort : au pire on re-alerte un peu plus tôt que prévu


def _clear_alert_state(config: Config) -> None:
    _alert_state_file(config).unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Dead man's switch pour le pipeline OpenCode.")
    parser.add_argument("--quiet", action="store_true", help="N'affiche rien sur stdout si tout va bien.")
    args = parser.parse_args()

    configure_logging(default_level="WARNING")
    logger = logging.getLogger(__name__)

    config = Config()
    healthy, message = check_heartbeat(config)
    # Jamais en dry-run : DRY_RUN concerne les actions du pipeline (push, MR, notes),
    # pas la surveillance. L'hériter couperait les vraies alertes « silence radio ».
    # Le watchdog est indépendant du DRY_RUN et des plafonds du pipeline.
    # Tous les canaux restent best-effort ; le cooldown s'applique dès qu'au
    # moins un canal a confirmé la livraison (convention historique).
    notifier = NotificationFanout(
        TelegramClient(config.telegram_bot_token, dry_run=False, max_messages_per_run=None),
        slack_webhook_url=config.slack_webhook_url,
        resend_api_key=config.resend_api_key,
        email_from=config.email_from,
        email_to=config.email_to,
        dry_run=False,
        max_messages_per_run=None,
    )

    if healthy:
        if _alert_state_file(config).exists():
            # On était en alerte, et ça va mieux maintenant : ferme la boucle.
            if notifier.send_message(
                config.telegram_chat_id,
                f"✅ *Pipeline OpenCode rétabli* — {message}",
            ):
                _clear_alert_state(config)
            else:
                logger.warning("Message de rétablissement non délivré : état d'alerte conservé, nouvel essai au prochain passage")
        if not args.quiet:
            print(f"✅ {message}")
        return 0

    logger.error(message)
    print(f"❌ {message}")

    if _should_send_alert(config):
        if notifier.send_message(
            config.telegram_chat_id,
            f"🚨 *Alerte pipeline OpenCode* — silence radio\n{message}",
        ):
            _record_alert_sent(config)
        else:
            # Pas de cooldown pour une alerte qui n'est pas partie : on réessaie au prochain passage.
            logger.error("Alerte NON délivrée sur aucun canal — nouvel essai au prochain passage du watchdog")
    else:
        logger.warning("Alerte supprimée (cooldown de %ds pas encore écoulé depuis la dernière)", config.watchdog_alert_cooldown_sec)

    return 1


if __name__ == "__main__":
    sys.exit(main())
