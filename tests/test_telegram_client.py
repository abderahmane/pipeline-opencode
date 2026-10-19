"""Tests de opencode_pipeline.telegram_client."""
from __future__ import annotations

import requests

from opencode_pipeline.telegram_client import (
    TelegramClient,
    markdown_unbalanced,
    redact_token,
)


class FakeResponse:
    def __init__(self, ok=True, status_code=200, text=""):
        self.ok = ok
        self.status_code = status_code
        self.text = text


def test_send_message_dry_run_does_not_call_api(monkeypatch):
    client = TelegramClient("fake-token", dry_run=True)
    called = {"n": 0}
    monkeypatch.setattr(requests, "post", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    client.send_message("12345", "un message")
    assert called["n"] == 0


def test_send_message_without_token_does_not_raise(monkeypatch):
    client = TelegramClient("", dry_run=False)
    called = {"n": 0}
    monkeypatch.setattr(requests, "post", lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    client.send_message("12345", "un message")  # ne doit pas lever d'exception
    assert called["n"] == 0


def test_send_message_success(monkeypatch):
    client = TelegramClient("fake-token", dry_run=False)
    captured = {}

    def fake_post(url, json, timeout):
        captured["url"] = url
        captured["json"] = json
        return FakeResponse(ok=True)

    monkeypatch.setattr(requests, "post", fake_post)
    client.send_message("12345", "hello")
    assert "fake-token" in captured["url"]
    assert captured["json"]["chat_id"] == "12345"
    assert captured["json"]["text"] == "hello"


def test_send_message_http_error_does_not_raise(monkeypatch):
    client = TelegramClient("fake-token", dry_run=False)
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(ok=False, status_code=403, text="Forbidden"))
    client.send_message("12345", "hello")  # ne doit pas lever d'exception


def test_send_message_network_error_does_not_raise(monkeypatch):
    client = TelegramClient("fake-token", dry_run=False)

    def raise_error(*a, **k):
        raise requests.ConnectionError("réseau coupé")

    monkeypatch.setattr(requests, "post", raise_error)
    client.send_message("12345", "hello")  # ne doit pas lever d'exception


# ---------------------------------------------------------------------------
# Rate-limiting
# ---------------------------------------------------------------------------

def test_rate_limit_caps_messages_and_warns_once(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(ok=True))
    client = TelegramClient("fake-token", dry_run=False, max_messages_per_run=3)

    for i in range(6):
        client.send_message("123", f"message {i}")

    assert client.suppressed_count == 3  # messages 3, 4, 5


def test_rate_limit_bypass_always_sends(monkeypatch):
    sent = []
    monkeypatch.setattr(requests, "post", lambda url, json, timeout: sent.append(json["text"]) or FakeResponse(ok=True))
    client = TelegramClient("fake-token", dry_run=False, max_messages_per_run=1)

    client.send_message("123", "a")  # consomme le quota
    client.send_message("123", "b")  # supprimé + avertissement
    before = len(sent)
    client.send_message("123", "récap important", bypass_rate_limit=True)
    assert len(sent) == before + 1
    assert "récap important" in sent


def test_rate_limit_none_disables_limit(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(ok=True))
    client = TelegramClient("fake-token", dry_run=False, max_messages_per_run=None)
    for i in range(20):
        client.send_message("123", f"msg{i}")
    assert client.suppressed_count == 0


def test_rate_limit_zero_or_negative_treated_as_immediate_limit(monkeypatch):
    """max_messages_per_run=0 : tout est supprimé sauf le bypass."""
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(ok=True))
    client = TelegramClient("fake-token", dry_run=False, max_messages_per_run=0)
    client.send_message("123", "a")
    assert client.suppressed_count == 1


# ---------------------------------------------------------------------------
# Masquage du token : les exceptions requests embarquent l'URL complète
# ---------------------------------------------------------------------------

def test_network_error_does_not_leak_token_in_logs(monkeypatch, caplog):
    token = "123456:SECRET-token_value"

    def boom(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(requests, "post", boom)
    client = TelegramClient(token, dry_run=False)
    with caplog.at_level("DEBUG"):
        client.send_message("123", "bonjour")
    assert "Erreur réseau" in caplog.text
    assert token not in caplog.text
    assert "SECRET-token_value" not in caplog.text


def test_redact_token_masks_known_token_and_url_pattern():
    text = "failed: /bot123456:SECRET-abc_def/sendMessage"
    assert "SECRET-abc_def" not in redact_token(text)  # via le format d'URL, sans connaître le token
    assert "oddtoken" not in redact_token("erreur oddtoken ici", token="oddtoken")  # token hors format
    assert redact_token("rien à masquer") == "rien à masquer"


def test_send_message_without_chat_id_does_not_call_the_api(monkeypatch):
    """Sans TELEGRAM_CHAT_ID (plus de valeur par défaut codée en dur), on n'envoie rien
    plutôt que de provoquer un HTTP 400 à chaque notification."""
    def must_not_be_called(*a, **k):
        raise AssertionError("l'API Telegram ne doit pas être appelée sans chat id")

    monkeypatch.setattr(requests, "post", must_not_be_called)
    TelegramClient("fake-token").send_message("", "bonjour")  # ne lève pas


# ---------------------------------------------------------------------------
# Lot 6 : valeur de retour, repli sans Markdown sur HTTP 400, comptage
# ---------------------------------------------------------------------------

def test_send_message_returns_true_only_when_delivered(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(ok=True))
    assert TelegramClient("fake-token", dry_run=False).send_message("1", "x") is True
    assert TelegramClient("fake-token", dry_run=True).send_message("1", "x") is False
    assert TelegramClient("", dry_run=False).send_message("1", "x") is False
    assert TelegramClient("fake-token", dry_run=False).send_message("", "x") is False
    monkeypatch.setattr(requests, "post", lambda *a, **k: FakeResponse(ok=False, status_code=403, text="Forbidden"))
    assert TelegramClient("fake-token", dry_run=False).send_message("1", "x") is False


def test_markdown_unbalanced_detection():
    # Cas réel (run #19) : l'underscore de « merge_requests » hors code span ouvre
    # une entité italique jamais fermée — Telegram refuse tout le message.
    assert markdown_unbalanced("https://gitlab.com/x/y/-/merge_requests/23") is True
    assert markdown_unbalanced("échec dans my_var_name *") is True  # * isolé
    assert markdown_unbalanced("branche feat_ab livrée") is True    # _ impair
    # Équilibrés : entités appariées, paires protégées par code span ou lien.
    assert markdown_unbalanced("✅ *Run terminé* — branche `feat_a_b`") is False
    assert markdown_unbalanced("`todo-backend` : MR créée\n  [MR](https://gitlab.com/x/-/merge_requests/23)") is False
    assert markdown_unbalanced("message sans aucun marqueur") is False
    # L'underscore de la cible du lien ne compte pas (non scannée par Telegram).
    assert markdown_unbalanced("voir [la note](https://x/y_a_b)") is False


def test_markdown_unbalanced_is_sent_plain_without_doomed_request(monkeypatch):
    # Message dont l'underscore d'URL ouvrirait une entité non fermée : envoyé
    # directement SANS parse_mode (une seule requête, pas de 400 à aller chercher).
    calls = []

    def fake_post(url, json, timeout):
        calls.append(dict(json))
        return FakeResponse(ok=True)

    monkeypatch.setattr(requests, "post", fake_post)
    text = "MR : https://gitlab.com/abdasidi/todo-backend/-/merge_requests/23"
    assert TelegramClient("fake-token", dry_run=False).send_message("1", text) is True
    assert len(calls) == 1
    assert "parse_mode" not in calls[0]
    assert calls[0]["text"] == text


def test_markdown_rejected_with_400_is_resent_as_plain_text(monkeypatch):
    # Message équilibré pour le détecteur local mais refusé par Telegram (lien non
    # fermé : le repli 400 reste la dernière ligne de défense).
    calls = []

    def fake_post(url, json, timeout):
        calls.append(dict(json))
        if "parse_mode" in json:
            return FakeResponse(ok=False, status_code=400, text="Bad Request: can't parse entities")
        return FakeResponse(ok=True)

    monkeypatch.setattr(requests, "post", fake_post)
    assert TelegramClient("fake-token", dry_run=False).send_message("1", "voir [la note](https://x/y") is True
    assert ["parse_mode" in c for c in calls] == [True, False]
    assert calls[0]["text"] == calls[1]["text"]


def test_failed_sends_do_not_consume_the_rate_limit(monkeypatch):
    answers = iter([FakeResponse(ok=False, status_code=500)] * 2 + [FakeResponse(ok=True)] * 2)
    monkeypatch.setattr(requests, "post", lambda *a, **k: next(answers))
    client = TelegramClient("fake-token", dry_run=False, max_messages_per_run=2)
    assert [client.send_message("1", m) for m in "abcd"] == [False, False, True, True]
    assert client.suppressed_count == 0
