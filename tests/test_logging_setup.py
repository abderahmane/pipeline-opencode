"""Tests de opencode_pipeline.logging_setup."""
from __future__ import annotations

import json
import logging

from opencode_pipeline.logging_setup import JsonFormatter, configure_logging


def _capture_output(capsys, configure_kwargs=None):
    configure_logging(**(configure_kwargs or {}))
    logging.getLogger("test.module").warning("message de test avec %s", "un paramètre")
    return capsys.readouterr().err.strip()


def test_configure_logging_default_is_text_format(monkeypatch, capsys):
    monkeypatch.delenv("LOG_FORMAT", raising=False)
    output = _capture_output(capsys)
    assert "message de test avec un paramètre" in output
    # Format texte : pas censé être du JSON parseable. Lot 83 (B011) :
    # raise AssertionError au lieu d'assert False (que python -O élimine).
    try:
        json.loads(output)
        raise AssertionError("le format par défaut ne devrait pas être du JSON")
    except json.JSONDecodeError:
        pass


def test_configure_logging_json_format_produces_valid_json(monkeypatch, capsys):
    monkeypatch.setenv("LOG_FORMAT", "json")
    output = _capture_output(capsys)
    parsed = json.loads(output)  # ne doit pas lever
    assert parsed["message"] == "message de test avec un paramètre"
    assert parsed["level"] == "WARNING"
    assert parsed["logger"] == "test.module"
    assert "timestamp" in parsed


def test_configure_logging_respects_log_level_env(monkeypatch, capsys):
    monkeypatch.setenv("LOG_LEVEL", "ERROR")
    monkeypatch.delenv("LOG_FORMAT", raising=False)
    configure_logging()
    logging.getLogger("test").info("ne doit pas apparaître")
    logging.getLogger("test").error("doit apparaître")
    output = capsys.readouterr().err
    assert "ne doit pas apparaître" not in output
    assert "doit apparaître" in output


def test_configure_logging_returns_effective_level_name(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")  # minuscules, doit être normalisé
    assert configure_logging() == "DEBUG"


def test_configure_logging_invalid_level_falls_back_to_info(monkeypatch, capsys):
    monkeypatch.setenv("LOG_LEVEL", "PAS_UN_NIVEAU_VALIDE")
    configure_logging()
    logging.getLogger("test").info("visible car repli sur INFO")
    assert "visible car repli sur INFO" in capsys.readouterr().err


def test_configure_logging_is_idempotent(monkeypatch):
    monkeypatch.delenv("LOG_FORMAT", raising=False)
    configure_logging()
    configure_logging()
    configure_logging()
    assert len(logging.getLogger().handlers) == 1


def test_json_formatter_includes_exception_traceback():
    formatter = JsonFormatter()
    try:
        raise ValueError("erreur de test")
    except ValueError:
        record = logging.LogRecord(
            name="test", level=logging.ERROR, pathname=__file__, lineno=1,
            msg="échec", args=(), exc_info=__import__("sys").exc_info(),
        )
    output = formatter.format(record)
    parsed = json.loads(output)
    assert "exception" in parsed
    assert "ValueError: erreur de test" in parsed["exception"]


def test_json_formatter_omits_exception_key_when_none():
    formatter = JsonFormatter()
    record = logging.LogRecord(
        name="test", level=logging.INFO, pathname=__file__, lineno=1,
        msg="ok", args=(), exc_info=None,
    )
    parsed = json.loads(formatter.format(record))
    assert "exception" not in parsed
