"""Opt-in Telegram supervisor for the V2 synthetic mobile checkpoint only."""

from __future__ import annotations

import argparse
import hmac
import json
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class TransportError(RuntimeError):
    """Redacted transport failure."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    confirmation_seconds: int = 120
    max_message_age: int = 120
    future_skew: int = 5
    poll_timeout: int = 25
    poll_limit: int = 25
    network_timeout: int = 35
    max_response_bytes: int = 1_048_576

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("enabled")
        for name, lo, hi in (
            ("confirmation_seconds", 1, 600),
            ("max_message_age", 1, 600),
            ("future_skew", 0, 30),
            ("poll_timeout", 0, 50),
            ("poll_limit", 1, 100),
            ("network_timeout", 1, 120),
            ("max_response_bytes", 1, 1_048_576),
        ):
            value = getattr(self, name)
            if type(value) is not int or not lo <= value <= hi:
                raise ValueError(name)
        if self.network_timeout <= self.poll_timeout:
            raise ValueError("network timeout must exceed polling timeout")


class BotAPI:
    def __init__(self, token: str, *, config: Config | None = None):
        self.config = config if config is not None else Config(enabled=True)
        if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{30,100}", token):
            raise ValueError("Invalid Telegram token")
        self._token = token
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def call(self, method: str, params: dict[str, Any]) -> Any:
        if not self.config.enabled:
            raise TransportError("Telegram désactivé")
        if method not in ("getUpdates", "sendMessage"):
            raise ValueError("Unsupported Telegram method")
        req = Request(
            "https://api.telegram.org/bot" + self._token + "/" + method,
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener.open(req, timeout=self.config.network_timeout) as response:
                raw = response.read(self.config.max_response_bytes + 1)
            if len(raw) > self.config.max_response_bytes:
                raise ValueError("oversize")
            row = json.loads(raw)
            if (
                not isinstance(row, dict)
                or row.get("ok") is not True
                or "result" not in row
            ):
                raise ValueError("invalid response")
            return row["result"]
        except (OSError, ValueError, TypeError):
            raise TransportError("Telegram indisponible") from None


HELP = "Commandes : /statut, /pause, /confirmer CODE, /annuler, /aide. Reprise sur l’hôte uniquement."
UNAVAILABLE = "État indisponible ou non authentifié."


class Controller:
    def __init__(
        self,
        operator: int,
        status: Callable[[], dict[str, Any]],
        pause: Callable[[str], bool],
        *,
        started: int,
        config: Config | None = None,
    ):
        self.config = config if config is not None else Config(enabled=True)
        if type(operator) is not int or not 0 < operator < 2**52:
            raise ValueError("Invalid operator")
        self.operator = operator
        self.status = status
        self.pause = pause
        self.started = started
        self.last_update = -1
        self.pending: tuple[str, str, int] | None = None

    def snapshot(self) -> dict[str, Any]:
        row = self.status()
        if (
            row.get("synthetic") is not True
            or row.get("production_ready") is not False
            or row.get("publication_authorized") is not False
            or not isinstance(row.get("checkpoint_sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", row["checkpoint_sha256"])
            or type(row.get("passed_launches")) is not int
            or type(row.get("total_launches")) is not int
            or not 0 <= row["passed_launches"] <= row["total_launches"] <= 10000
            or row.get("last_status")
            not in ("PASS", "RUNNING", "BLOCKED", "INTERRUPTED", "NOT_RUN")
            or type(row.get("pause_requested")) is not bool
        ):
            raise ValueError("Invalid synthetic checkpoint")
        return row

    @staticmethod
    def can_pause(row: dict[str, Any]) -> bool:
        return (
            not row["pause_requested"]
            and row["last_status"] != "BLOCKED"
            and row["passed_launches"] < row["total_launches"]
        )

    def handle(self, update: Any, *, now: int) -> str | None:
        if (
            not self.config.enabled
            or not isinstance(update, dict)
            or type(update.get("update_id")) is not int
        ):
            return None
        msg = update.get("message")
        if not isinstance(msg, dict):
            return None
        sender, chat = msg.get("from"), msg.get("chat")
        date, command = msg.get("date"), msg.get("text")
        if (
            not isinstance(sender, dict)
            or not isinstance(chat, dict)
            or "forward_origin" in msg
            or "via_bot" in msg
            or "sender_chat" in msg
            or msg.get("is_automatic_forward") is True
            or type(sender.get("id")) is not int
            or sender["id"] != self.operator
            or sender.get("is_bot") is not False
            or type(chat.get("id")) is not int
            or chat["id"] != self.operator
            or chat.get("type") != "private"
            or type(date) is not int
            or not max(self.started, now - self.config.max_message_age)
            <= date
            <= now + self.config.future_skew
            or not isinstance(command, str)
            or len(command) > 100
            or update["update_id"] <= self.last_update
        ):
            return None
        self.last_update = update["update_id"]
        if command == "/annuler":
            self.pending = None
            return "Confirmation annulée."
        if command == "/aide":
            return HELP
        match = re.fullmatch(r"/confirmer ([0-9a-f]{32})", command)
        if command not in ("/statut", "/pause") and match is None:
            return HELP
        try:
            if match:
                pending, self.pending = self.pending, None
                if (
                    pending is None
                    or now >= pending[2]
                    or not hmac.compare_digest(match[1], pending[0])
                ):
                    return "Confirmation invalide ou expirée."
                row = self.snapshot()
                if not hmac.compare_digest(
                    row["checkpoint_sha256"], pending[1]
                ) or not self.can_pause(row):
                    return "État modifié ; recommencez la demande."
                if self.pause(pending[1]) is not True:
                    return "Pause non confirmée ; vérifiez /statut."
                return "Demande de pause enregistrée ; prise en compte au prochain contrôle du runner."
            row = self.snapshot()
            if command == "/statut":
                pause = "demandée" if row["pause_requested"] else "non demandée"
                return (
                    f"Qualification synthétique : {row['passed_launches']}/{row['total_launches']} ; "
                    f"état {row['last_status']} ; pause {pause}. Aucun statut LIVE attesté."
                )
            self.pending = None
            if not self.can_pause(row):
                return "Pause non disponible."
            code = secrets.token_hex(16)
            self.pending = (
                code,
                row["checkpoint_sha256"],
                now + self.config.confirmation_seconds,
            )
            return (
                f"Confirmez la pause dans les {self.config.confirmation_seconds} secondes : /confirmer "
                + code
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.pending = None
            return UNAVAILABLE


def poll_once(
    api: BotAPI,
    controller: Controller,
    offset: int | None,
    *,
    clock: Callable[[], float] = time.time,
) -> int | None:
    if not controller.config.enabled:
        return offset
    params: dict[str, Any] = {
        "timeout": controller.config.poll_timeout,
        "limit": controller.config.poll_limit,
        "allowed_updates": ["message"],
    }
    if offset is not None:
        params["offset"] = offset
    updates = api.call("getUpdates", params)
    if (
        not isinstance(updates, list)
        or len(updates) > controller.config.poll_limit
        or any(
            not isinstance(u, dict)
            or type(u.get("update_id")) is not int
            or not 0 <= u["update_id"] < 2**53 - 1
            for u in updates
        )
    ):
        raise TransportError("Telegram indisponible")
    for update in sorted(updates, key=lambda u: u["update_id"]):
        ident = update["update_id"]
        if offset is not None and ident < offset:
            continue
        answer = controller.handle(update, now=int(clock()))
        if answer is not None:
            api.call(
                "sendMessage",
                {
                    "chat_id": controller.operator,
                    "text": answer,
                    "protect_content": True,
                },
            )
        offset = ident + 1
    return offset


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint-dir", type=Path, required=True)
    parser.add_argument("--checkpoint-key-file", type=Path, required=True)
    parser.add_argument("--bot-token-file", type=Path, required=True)
    parser.add_argument("--operator-id", type=int, required=True)
    parser.add_argument("--enable-telegram", action="store_true", required=True)
    for name in (
        "confirmation_seconds",
        "max_message_age",
        "future_skew",
        "poll_timeout",
        "poll_limit",
        "network_timeout",
        "max_response_bytes",
    ):
        parser.add_argument(
            "--" + name.replace("_", "-"), type=int, default=getattr(Config(), name)
        )
    args = parser.parse_args()
    # Imported only by the real entry point; unit tests never use real network or runner.
    from opencode_pipeline.v2_acceptance_resume import read_private
    from scripts import v2_ext_mobile, v2_ext_runner_resume

    try:
        repo = Path(__file__).resolve().parent.parent
        paths = (args.checkpoint_dir, args.checkpoint_key_file, args.bot_token_file)
        if (
            any(p.resolve().is_relative_to(repo) for p in paths)
            or len({p.resolve() for p in paths}) != 3
        ):
            raise ValueError("Private paths must be distinct and outside Git")
        root = v2_ext_mobile.private_root(args.checkpoint_dir)
        key = v2_ext_runner_resume.load_key(args.checkpoint_key_file)
        token = read_private(args.bot_token_file, 150).strip().decode("ascii")
        config = Config(
            enabled=args.enable_telegram,
            **{
                name: getattr(args, name)
                for name in Config.__dataclass_fields__
                if name != "enabled"
            },
        )
        api = BotAPI(token, config=config)
        controller = Controller(
            args.operator_id,
            lambda: v2_ext_mobile.status(root, key),
            lambda digest: v2_ext_mobile.request_pause(root, key, digest),
            started=int(time.time()),
            config=config,
        )
        offset = None
        while True:
            offset = poll_once(api, controller, offset)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, TransportError):
        parser.exit(
            2,
            "V2 Telegram : configuration ou transport indisponible ; vérifier localement.\n",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
