"""Notifications Telegram + Slack + e-mail : pas de réseau externe en tests."""
from __future__ import annotations

from unittest.mock import Mock

import requests

from opencode_pipeline import statuses
from opencode_pipeline.config import Config
from opencode_pipeline.hardening import SECRET_ENV_VARS, untrusted_env
from opencode_pipeline.notification_client import NotificationFanout
from opencode_pipeline.output_redaction import redact_known


class FakeTelegram:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.calls: list[tuple] = []
        self.suppressed_count = 2

    def send_message(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.ok


def factory(**kwargs) -> NotificationFanout:
    return NotificationFanout(FakeTelegram(False), slack_webhook_url="https://hooks.slack.com/services/A/B/C",
                              resend_api_key="resend_fake", email_from="bot@example.org",
                              email_to=["admin@example.org"], **kwargs)


def test_config_is_opt_in_and_framework_python_already_supported(monkeypatch):
    for key in ("SLACK_WEBHOOK_URL", "RESEND_API_KEY", "EMAIL_FROM", "EMAIL_TO"):
        monkeypatch.delenv(key, raising=False)
    config = Config()
    assert not config.slack_webhook_url and not config.resend_api_key and not config.email_to
    assert Config.__annotations__["email_to"] is not None
    from opencode_pipeline.config import REPO_TYPE_ALIASES
    assert all(REPO_TYPE_ALIASES[x] == "python" for x in ("django", "flask", "fastapi"))


def test_telegram_still_works_without_optional_channels(monkeypatch):
    def fail_network(*args, **kwargs):
        raise AssertionError("aucun appel externe si Slack et e-mail sont désactivés")
    monkeypatch.setattr(requests, "post", fail_network)
    tg = FakeTelegram()
    client = NotificationFanout(tg)
    assert client.send_message("123", "hello") is True
    assert len(tg.calls) == 1
    assert client.suppressed_count == 2


def test_slack_and_email_both_receive_with_telegram_and_redaction(monkeypatch):
    secret = "newfake-pipeline-secret-1234"
    monkeypatch.setenv("RESEND_API_KEY", secret)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Mock(status_code=200 if "slack.com" in url else 201, text="ok")

    monkeypatch.setattr(requests, "post", post)
    tg = FakeTelegram()
    client = factory()
    client.telegram = tg
    assert client.send_message("123", f"réussite {secret}") is True
    assert len(tg.calls) == 1
    assert len(calls) == 2
    assert calls[0][0] == "https://hooks.slack.com/services/A/B/C"
    assert calls[0][1]["json"]["text"] == "réussite ***"
    assert calls[0][1]["allow_redirects"] is False
    assert calls[1][0] == "https://api.resend.com/emails"
    assert calls[1][1]["json"]["to"] == ["admin@example.org"]
    assert calls[1][1]["json"]["text"] == "réussite ***"
    assert calls[1][1]["headers"]["Authorization"] == "Bearer resend_fake"


def test_slack_failure_does_not_block_email(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if "slack" in url:
            raise requests.Timeout("timeout")
        return Mock(status_code=201)

    monkeypatch.setattr(requests, "post", post)
    client = factory()
    assert client.send_message("", "alerte") is True
    assert len(calls) == 2


def test_all_channels_fail_without_raising(monkeypatch, caplog):
    monkeypatch.setattr(requests, "post", lambda *a, **kw: Mock(status_code=403, text="private"))
    assert factory().send_message("", "alerte") is False
    assert "private" not in caplog.text
    assert "resend_fake" not in caplog.text


def test_dry_run_never_calls_slack_or_resend(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: 1/0)
    client = factory(dry_run=True)
    assert client.send_message("", "essai") is False


def test_extra_channels_rate_limited_but_final_summary_is_not(monkeypatch):
    calls = []
    monkeypatch.setattr(requests, "post", lambda url, **kwargs: (calls.append(url) or Mock(status_code=200 if "slack" in url else 201, text="ok")))
    client = factory(max_messages_per_run=1)
    client.send_message("", "a")
    client.send_message("", "b")
    client.send_message("", "récap", bypass_rate_limit=True)
    assert len(calls) == 4  # 2 canaux * 2 messages, le milieu est supprimé


def test_slack_webhook_not_arbitrary_url_and_not_followed(monkeypatch):
    seen = []
    monkeypatch.setattr(requests, "post", lambda url, **kwargs: (seen.append(url) or Mock(status_code=201)))
    client = NotificationFanout(FakeTelegram(False), slack_webhook_url="https://evil.example/services/foo")
    assert client.send_message("", "alerte") is False
    assert seen == []


def test_email_addresses_invalid_do_not_send(monkeypatch):
    calls = []
    monkeypatch.setattr(requests, "post", lambda url, **kwargs: (calls.append(url) or Mock(status_code=201)))
    client = NotificationFanout(FakeTelegram(False), resend_api_key="fake", email_from="from@example.com\r\nBcc: evil",
                                email_to=["to@example.org"])
    assert client.send_message("", "alerte") is False
    assert calls == []


def test_extras_secrets_never_appear_in_agent_environment(monkeypatch):
    env = {"PATH": "/usr/bin", "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/SECRET",
           "RESEND_API_KEY": "re_token_fake"}
    assert "SLACK_WEBHOOK_URL" in SECRET_ENV_VARS
    assert "RESEND_API_KEY" in SECRET_ENV_VARS
    assert "SLACK_WEBHOOK_URL" not in untrusted_env(env)
    assert "RESEND_API_KEY" not in untrusted_env(env)
    assert "***" in redact_known(env["SLACK_WEBHOOK_URL"], env)


def test_workflows_pass_configuration_and_notify_both_channels():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    for filename in ("pipeline.yml", "pipeline-flutter.yml"):
        text = (root / ".github" / "workflows" / filename).read_text()
        for name in ("SLACK_WEBHOOK_URL", "RESEND_API_KEY", "EMAIL_FROM", "EMAIL_TO"):
            assert f'ecrire {name} "${name}"' in text
        assert "Notification Telegram de fin de run" in text
        assert "Notification Slack et e-mail de fin de run" in text
        assert "always()" in text


def test_notifications_exit_through_pipeline_only():
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    pipeline = (root / "docker/egress-proxy/allowlist.txt").read_text()
    agent = (root / "docker/egress-proxy/allowlist-agent.txt").read_text()
    for hostname in ("hooks.slack.com", "api.resend.com"):
        assert hostname in pipeline and hostname not in agent


def test_check_config_reports_incomplete_email_and_invalid_slack(config):
    from opencode_pipeline.config_check import check_notification_channels
    config.resend_api_key = "resend_fake"
    assert not check_notification_channels(config).ok
    config.resend_api_key = ""
    config.slack_webhook_url = "http://attacker.invalid/secret"
    result = check_notification_channels(config)
    assert not result.ok and result.critical
    assert "attacker.invalid" not in result.detail


def test_check_config_reports_enabled_channels_without_secret_leak(config):
    from opencode_pipeline.config_check import check_notification_channels
    config.slack_webhook_url = "https://hooks.slack.com/services/SECRET"
    config.resend_api_key = "resend_secret"
    config.email_from = "bot@example.org"
    config.email_to = ["ops@example.org"]
    result = check_notification_channels(config)
    assert result.ok
    assert "resend_secret" not in result.detail
    assert "SECRET" not in result.detail


def test_slack_escapes_mass_mentions_and_email_remains_plain_text(monkeypatch):
    """Un titre d'issue ne doit pas pouvoir déclencher <!channel> / <!here>."""
    posts = []
    def fake_post(url, **kwargs):
        posts.append((url, kwargs))
        return Mock(status_code=200 if "slack.com" in url else 201, text="ok")
    monkeypatch.setattr(requests, "post", fake_post)
    text = "Issue <red> & <!channel> <!here> <@U1234>"
    assert factory().send_message("", text) is True
    assert posts[0][1]["json"]["text"] == (
        "Issue &lt;red&gt; &amp; &lt;!channel&gt; &lt;!here&gt; &lt;@U1234&gt;"
    )
    assert posts[1][1]["json"]["text"] == text


def test_extra_channels_use_custom_status_labels(monkeypatch):
    posts = []
    def fake_post(url, **kwargs):
        posts.append((url, kwargs))
        return Mock(status_code=200 if "slack.com" in url else 201, text="ok")
    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(statuses, "LABELS", statuses.StatusLabels(
        todo="statut::à_faire", in_progress="statut::en_cours",
        to_test="statut::à_valider", error="statut::échec",
    ))
    assert factory().send_message("", "status::todo → status::to_test ; status::error")
    assert len(posts) == 2
    for _url, params in posts:
        message = params["json"]["text"]
        assert "statut::à_faire" in message
        assert "statut::à_valider" in message
        assert "statut::échec" in message
        assert "status::todo" not in message


def test_unexpected_telegram_exception_does_not_stop_other_channels(monkeypatch):
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return Mock(status_code=200 if "slack.com" in url else 201, text="ok")

    monkeypatch.setattr(requests, "post", post)
    telegram = Mock()
    telegram.send_message.side_effect = RuntimeError("boom")
    client = NotificationFanout(telegram, slack_webhook_url="https://hooks.slack.com/services/A/B/C",
                                resend_api_key="resend_fake", email_from="bot@example.org",
                                email_to=["admin@example.org"])
    assert client.send_message("123", "hello") is True  # Slack et e-mail ont livré malgré Telegram
    assert any("slack.com" in url for url in calls)
