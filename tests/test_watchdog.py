"""Tests de watchdog.py (dead man's switch)."""
from __future__ import annotations

import datetime as dt
from unittest.mock import patch

import watchdog
from watchdog import check_heartbeat


def test_check_heartbeat_missing_file(config):
    healthy, msg = check_heartbeat(config)
    assert healthy is False
    assert "Aucun heartbeat" in msg


def test_check_heartbeat_fresh(config):
    config.heartbeat_max_age_sec = 3600
    config.heartbeat_file.write_text(dt.datetime.now(dt.UTC).isoformat())
    healthy, msg = check_heartbeat(config)
    assert healthy is True
    assert "OK" in msg


def test_check_heartbeat_stale(config):
    config.heartbeat_max_age_sec = 3600  # 1h
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=3)
    config.heartbeat_file.write_text(old.isoformat())
    healthy, msg = check_heartbeat(config)
    assert healthy is False
    assert "aucun nouveau run n'a acquis le verrou" in msg


def test_check_heartbeat_corrupted(config):
    config.heartbeat_file.write_text("pas une date")
    healthy, msg = check_heartbeat(config)
    assert healthy is False
    assert "illisible" in msg.lower() or "corrompu" in msg.lower()


def test_check_heartbeat_handles_naive_datetime(config):
    """Un ancien heartbeat écrit sans timezone ne doit pas planter (compat)."""
    config.heartbeat_max_age_sec = 3600
    naive = (dt.datetime.now() - dt.timedelta(minutes=5)).isoformat()  # pas de tzinfo
    config.heartbeat_file.write_text(naive)
    healthy, msg = check_heartbeat(config)
    assert healthy is True


def test_check_heartbeat_exactly_at_threshold_is_still_healthy(config):
    config.heartbeat_max_age_sec = 3600
    just_inside = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=3599)
    config.heartbeat_file.write_text(just_inside.isoformat())
    healthy, _ = check_heartbeat(config)
    assert healthy is True


# ---------------------------------------------------------------------------
# Cooldown entre alertes répétées + rétablissement
# ---------------------------------------------------------------------------

def test_should_send_alert_true_when_no_prior_state(config):
    assert watchdog._should_send_alert(config) is True


def test_should_send_alert_false_within_cooldown(config):
    config.watchdog_alert_cooldown_sec = 3600
    watchdog._record_alert_sent(config)
    assert watchdog._should_send_alert(config) is False


def test_should_send_alert_true_after_cooldown_expires(config):
    config.watchdog_alert_cooldown_sec = 3600
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
    watchdog._alert_state_file(config).write_text(old.isoformat())
    assert watchdog._should_send_alert(config) is True


def test_clear_alert_state_removes_file(config):
    watchdog._record_alert_sent(config)
    assert watchdog._alert_state_file(config).exists()
    watchdog._clear_alert_state(config)
    assert not watchdog._alert_state_file(config).exists()


def test_clear_alert_state_missing_file_does_not_raise(config):
    watchdog._clear_alert_state(config)  # ne doit pas lever


def test_full_cycle_alert_cooldown_recovery(config, monkeypatch):
    """Cycle complet : alerte -> cooldown respecté -> ré-alerte après expiration -> rétablissement."""
    config.heartbeat_max_age_sec = 60
    config.watchdog_alert_cooldown_sec = 3600
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
    config.heartbeat_file.write_text(old.isoformat())

    with patch.object(watchdog.TelegramClient, "send_message") as mock_send, \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):

        watchdog.main()
        assert mock_send.call_count == 1  # 1ère alerte

        watchdog.main()
        assert mock_send.call_count == 1  # supprimée par le cooldown

        expired = dt.datetime.now(dt.UTC) - dt.timedelta(hours=2)
        watchdog._alert_state_file(config).write_text(expired.isoformat())
        watchdog.main()
        assert mock_send.call_count == 2  # ré-alerte, cooldown expiré

        config.heartbeat_file.write_text(dt.datetime.now(dt.UTC).isoformat())
        watchdog.main()
        assert mock_send.call_count == 3
        assert "rétabli" in mock_send.call_args[0][1].lower()
        assert not watchdog._alert_state_file(config).exists()


# ---------------------------------------------------------------------------
# Lot 6 : alerte non délivrée, rétablissement raté, DRY_RUN, formats de date
# ---------------------------------------------------------------------------

def _stale(config):
    config.heartbeat_max_age_sec = 60
    config.watchdog_alert_cooldown_sec = 3600
    old = dt.datetime.now(dt.UTC) - dt.timedelta(hours=5)
    config.heartbeat_file.write_text(old.isoformat())


def test_undelivered_alert_is_not_recorded_and_is_retried(config):
    _stale(config)
    with patch.object(watchdog.TelegramClient, "send_message", return_value=False) as mock_send, \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):
        watchdog.main()
        watchdog.main()
    assert mock_send.call_count == 2  # pas de cooldown pour une alerte jamais partie
    assert not watchdog._alert_state_file(config).exists()


def test_failed_recovery_message_keeps_the_alert_state(config):
    config.heartbeat_max_age_sec = 3600
    watchdog._record_alert_sent(config)
    config.heartbeat_file.write_text(dt.datetime.now(dt.UTC).isoformat())
    with patch.object(watchdog.TelegramClient, "send_message", return_value=False), \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):
        watchdog.main()
    assert watchdog._alert_state_file(config).exists()


def test_watchdog_alerts_even_when_dry_run_is_set(config):
    _stale(config)
    config.dry_run = True
    with patch.object(watchdog, "TelegramClient") as client_cls, \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):
        client_cls.return_value.send_message.return_value = True
        watchdog.main()
    assert client_cls.call_args.kwargs["dry_run"] is False
    client_cls.return_value.send_message.assert_called_once()


def test_alert_state_with_z_or_naive_timestamp_is_understood(config):
    config.watchdog_alert_cooldown_sec = 3600
    recent = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).replace(tzinfo=None)
    state = watchdog._alert_state_file(config)
    state.write_text(recent.isoformat() + "Z")
    assert watchdog._should_send_alert(config) is False
    state.write_text(recent.isoformat())
    assert watchdog._should_send_alert(config) is False
    state.write_text("n'importe quoi")
    assert watchdog._should_send_alert(config) is True


def test_check_heartbeat_accepts_z_suffix(config):
    config.heartbeat_max_age_sec = 3600
    recent = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).replace(tzinfo=None)
    config.heartbeat_file.write_text(recent.isoformat() + "Z")
    assert check_heartbeat(config)[0] is True


def test_watchdog_fanout_delivers_alert_and_recovery_through_slack_and_email(config, monkeypatch):
    from unittest.mock import Mock

    import requests

    _stale(config)
    config.slack_webhook_url = "https://hooks.slack.com/services/A/B/C"
    config.resend_api_key = "re_test"
    config.email_from = "bot@example.org"
    config.email_to = ["ops@example.org"]
    posts = []
    def fake_post(url, **kwargs):
        posts.append((url, kwargs["json"]["text"]))
        return Mock(status_code=200 if "slack.com" in url else 201, text="ok")
    monkeypatch.setattr(requests, "post", fake_post)
    with patch.object(watchdog.TelegramClient, "send_message", return_value=False) as telegram_send, \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):
        assert watchdog.main() == 1
        assert watchdog._alert_state_file(config).exists()  # un canal a réussi
        assert len(posts) == 2
        assert "Alerte" in posts[0][1]
        assert watchdog.main() == 1
        assert len(posts) == 2  # cooldown commun conservé
        config.heartbeat_file.write_text(dt.datetime.now(dt.UTC).isoformat())
        assert watchdog.main() == 0
        assert len(posts) == 4
        assert "rétabli" in posts[2][1]
        assert not watchdog._alert_state_file(config).exists()
        assert telegram_send.call_count == 2  # alerte + rétablissement, pas le passage sous cooldown


def test_watchdog_retries_if_every_channel_fails(config, monkeypatch):
    from unittest.mock import Mock

    import requests

    _stale(config)
    config.slack_webhook_url = "https://hooks.slack.com/services/A/B/C"
    config.resend_api_key = "re_test"
    config.email_from = "bot@example.org"
    config.email_to = ["ops@example.org"]
    posts = []
    monkeypatch.setattr(requests, "post", lambda url, **kwargs:
                        (posts.append(url) or Mock(status_code=503, text="failed")))
    with patch.object(watchdog.TelegramClient, "send_message", return_value=False), \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):
        assert watchdog.main() == 1
        assert watchdog.main() == 1
    assert len(posts) == 4
    assert not watchdog._alert_state_file(config).exists()


def test_watchdog_slack_only_without_telegram(config, monkeypatch):
    from unittest.mock import Mock

    import requests

    _stale(config)
    config.telegram_bot_token = ""
    config.telegram_chat_id = ""
    config.slack_webhook_url = "https://hooks.slack.com/services/A/B/C"
    config.resend_api_key = ""
    config.email_from = ""
    config.email_to = []
    posts = []
    monkeypatch.setattr(requests, "post", lambda url, **kwargs:
                        (posts.append(url) or Mock(status_code=200, text="ok")))
    with patch.object(watchdog.TelegramClient, "send_message", return_value=False), \
         patch("watchdog.Config", return_value=config), \
         patch("sys.argv", ["watchdog.py", "--quiet"]):
        watchdog.main()
    assert len(posts) == 1
    assert watchdog._alert_state_file(config).exists()
