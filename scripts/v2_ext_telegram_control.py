"""Opt-in Telegram lifecycle controller. Backend must enforce atomic local policy."""

from __future__ import annotations

import hmac
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any, Protocol

from scripts.v2_ext_telegram import TransportError

COMMANDS = {
    "/lancer": "start",
    "/pause": "pause",
    "/reprendre": "resume",
    "/arreter": "stop",
}
TRANSITIONS = {
    "start": {
        "idle": "running",
        "stopped": "running",
        "completed": "running",
        "failed": "running",
    },
    "pause": {"running": "paused"},
    "resume": {"paused": "running"},
    "stop": {"running": "stopped", "paused": "stopped"},
}
STATES = frozenset(
    {
        "idle",
        "running",
        "paused",
        "stopped",
        "completed",
        "failed",
        "starting",
        "pausing",
        "resuming",
        "stopping",
        "blocked",
    }
)


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    operator_id: int | None = None
    allowed_actions: tuple[str, ...] = ()
    confirmation_seconds: int = 120
    max_message_age: int = 120
    future_tolerance: int = 5
    notifications: bool = False
    notification_states: tuple[str, ...] = tuple(sorted(STATES))
    poll_timeout: int = 25
    batch_size: int = 25

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.notifications) is not bool:
            raise ValueError("Invalid switches")
        if self.operator_id is not None and (
            type(self.operator_id) is not int or not 0 < self.operator_id < 2**52
        ):
            raise ValueError("Invalid operator")
        if self.enabled and self.operator_id is None:
            raise ValueError("Operator required")
        for value, low, high in (
            (self.confirmation_seconds, 1, 3600),
            (self.max_message_age, 1, 3600),
            (self.future_tolerance, 0, 60),
            (self.poll_timeout, 0, 30),
            (self.batch_size, 1, 100),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError("Invalid bounds")
        for values, allowed in (
            (self.allowed_actions, TRANSITIONS),
            (self.notification_states, STATES),
        ):
            if (
                not isinstance(values, tuple)
                or any(type(x) is not str or x not in allowed for x in values)
                or len(set(values)) != len(values)
            ):
                raise ValueError("Invalid allowlist")


def config_from_mapping(raw: dict[str, Any]) -> Config:
    """Load JSON-compatible settings; reject unknown keys and invalid lists."""
    if not isinstance(raw, dict) or set(raw) - {f.name for f in fields(Config)}:
        raise ValueError("Invalid configuration keys")
    values = dict(raw)
    for key in ("allowed_actions", "notification_states"):
        if key in values:
            if not isinstance(values[key], list):
                raise ValueError("Invalid list")
            values[key] = tuple(values[key])
    return Config(**values)


@dataclass(frozen=True)
class Snapshot:
    state: str
    revision: int


class Backend(Protocol):
    def snapshot(self) -> Snapshot: ...
    def request(self, action: str, expected_revision: int, request_id: str) -> bool:
        """Atomically authorize and record request iff revision matches; deduplicate ID durably."""
        ...


@dataclass(frozen=True)
class Pending:
    action: str
    snapshot: Snapshot
    code: str
    expires: int


class Controller:
    """Single consumer, serialized calls; no shell, model or runner access here."""

    def __init__(self, config: Config, backend: Backend, *, started: int):
        if type(started) is not int or started < 0:
            raise ValueError("Invalid start time")
        self.config = config
        self.backend = backend
        self.started = started
        self.last_update = -1
        self.pending: Pending | None = None
        self._last_notified: str | None = None

    def _snapshot(self) -> Snapshot:
        row = self.backend.snapshot()
        if (
            not isinstance(row, Snapshot)
            or type(row.state) is not str
            or row.state not in STATES
            or type(row.revision) is not int
            or row.revision < 0
        ):
            raise ValueError("Invalid runner state")
        return row

    def _help(self) -> str:
        commands = [
            cmd
            for cmd, action in COMMANDS.items()
            if action in self.config.allowed_actions
        ]
        return "Commandes : " + ", ".join(["/aide", "/statut", "/annuler", *commands])

    def handle(self, update: Any, *, now: int) -> str | None:
        cfg = self.config
        if (
            not cfg.enabled
            or type(now) is not int
            or now < self.started
            or not isinstance(update, dict)
        ):
            return None
        uid, msg = update.get("update_id"), update.get("message")
        if (
            type(uid) is not int
            or not self.last_update < uid < 2**53 - 1
            or not isinstance(msg, dict)
        ):
            return None
        sender, chat = msg.get("from"), msg.get("chat")
        date, command = msg.get("date"), msg.get("text")
        if (
            not isinstance(sender, dict)
            or not isinstance(chat, dict)
            or any(
                k in msg
                for k in (
                    "forward_origin",
                    "forward_from",
                    "forward_from_chat",
                    "forward_date",
                    "via_bot",
                    "sender_chat",
                )
            )
            or msg.get("is_automatic_forward") is True
            or type(sender.get("id")) is not int
            or sender["id"] != cfg.operator_id
            or sender.get("is_bot") is not False
            or type(chat.get("id")) is not int
            or chat["id"] != cfg.operator_id
            or chat.get("type") != "private"
            or type(date) is not int
            or not max(self.started, now - cfg.max_message_age)
            <= date
            <= now + cfg.future_tolerance
            or not isinstance(command, str)
            or len(command) > 100
        ):
            return None
        self.last_update = uid
        if command == "/annuler":
            self.pending = None
            return "Confirmation annulée."
        if command == "/aide":
            return self._help()
        match = re.fullmatch(r"/confirmer ([0-9a-f]{32})", command)
        if match:
            pending, self.pending = self.pending, None
            if (
                pending is None
                or now >= pending.expires
                or not hmac.compare_digest(match[1], pending.code)
            ):
                return "Confirmation invalide ou expirée."
            try:
                row = self._snapshot()
                if (
                    row != pending.snapshot
                    or pending.action not in cfg.allowed_actions
                    or row.state not in TRANSITIONS[pending.action]
                ):
                    return "État modifié ; recommencez la demande."
            except Exception:
                return "État indisponible."
            try:
                accepted = self.backend.request(
                    pending.action, row.revision, pending.code
                )
            except Exception:
                return "Résultat incertain ; vérifiez /statut avant toute nouvelle demande."
            if accepted is not True:
                return "Demande non confirmée ; vérifiez /statut."
            return (
                "Demande enregistrée ; vérifiez /statut pour son exécution effective."
            )
        if command == "/statut":
            try:
                return (
                    "État runner : "
                    + self._snapshot().state
                    + ". Aucun statut LIVE attesté."
                )
            except Exception:
                return "État indisponible."
        action = COMMANDS.get(command)
        if action is None:
            return self._help()
        self.pending = None
        if action not in cfg.allowed_actions:
            return "Commande indisponible."
        try:
            row = self._snapshot()
        except Exception:
            return "État indisponible."
        if row.state not in TRANSITIONS[action]:
            return "Transition indisponible."
        code = secrets.token_hex(16)
        self.pending = Pending(action, row, code, now + cfg.confirmation_seconds)
        return f"Confirmez {command} dans les {cfg.confirmation_seconds} secondes : /confirmer {code}"

    def notification(
        self, *, deliver: Callable[[str], None] | None = None
    ) -> str | None:
        """Record last state only after successful delivery (or local consumption)."""
        if not self.config.enabled or not self.config.notifications:
            return None
        try:
            state = self._snapshot().state
        except Exception:
            return None
        previous = self._last_notified
        if (
            previous is None
            or state == previous
            or state not in self.config.notification_states
        ):
            self._last_notified = state
            return None
        message = "Changement état runner : " + state + ". Aucun statut LIVE attesté."
        if deliver is not None:
            deliver(message)
        self._last_notified = state
        return message


def poll_once(
    api: Any,
    controller: Controller,
    offset: int | None,
    *,
    clock: Callable[[], float] = time.time,
) -> int | None:
    cfg = controller.config
    if not cfg.enabled:
        return offset
    params: dict[str, Any] = {
        "timeout": cfg.poll_timeout,
        "limit": cfg.batch_size,
        "allowed_updates": ["message"],
    }
    if offset is not None:
        if type(offset) is not int or not 0 <= offset < 2**53:
            raise ValueError("Invalid offset")
        params["offset"] = offset
    updates = api.call("getUpdates", params)
    if (
        not isinstance(updates, list)
        or len(updates) > cfg.batch_size
        or any(
            not isinstance(u, dict)
            or type(u.get("update_id")) is not int
            or not 0 <= u["update_id"] < 2**53 - 1
            for u in updates
        )
    ):
        raise TransportError("Telegram indisponible")

    def send(text: str) -> None:
        result = api.call(
            "sendMessage",
            {"chat_id": cfg.operator_id, "text": text, "protect_content": True},
        )
        if not isinstance(result, dict) or type(result.get("message_id")) is not int:
            raise TransportError("Telegram indisponible")

    for update in sorted(updates, key=lambda u: u["update_id"]):
        ident = update["update_id"]
        if offset is not None and ident < offset:
            continue
        answer = controller.handle(update, now=int(clock()))
        if answer is not None:
            send(answer)
        offset = ident + 1
    controller.notification(deliver=send)
    return offset
