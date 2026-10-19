"""Tri des échecs de l'IA : s'arrêter tout de suite sur une limite de débit ou une erreur permanente,
réessayer le reste (dont le « Bad Request » intermittent des modèles gratuits)."""
from __future__ import annotations

import subprocess

from opencode_pipeline import opencode_runner as runner
from opencode_pipeline.opencode_runner import classify_failure


def _run(tmp_path, monkeypatch, outputs, tries=3, exit_code=1, raise_timeout=False):
    calls: list = []

    def fake(cmd, **kw):
        calls.append(cmd)
        text = outputs[min(len(calls), len(outputs)) - 1]
        kw["stdout"].write(text)
        if raise_timeout:
            raise subprocess.TimeoutExpired(cmd, 1)
        return subprocess.CompletedProcess(cmd, 0 if text == "OK\n" else exit_code)

    monkeypatch.setattr(runner, "_run_ai", fake)
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    code, _ = runner.run_task(tmp_path, "salut", "m", 30, tmp_path / "l.log", max_tries=tries, retry_wait=0)
    return code, len(calls)


def test_classification():
    assert classify_failure("AI_APICallError: Too Many Requests") == "rate_limit"
    assert classify_failure("statusCode: 429") == "rate_limit"
    assert classify_failure("Error: rate limit exceeded, retry later") == "rate_limit"
    assert classify_failure("Error: OpenCode 1.18.0 or newer is required to use the free tier") == "permanent"
    assert classify_failure("HTTP 401 Unauthorized") == "permanent"
    assert classify_failure("Error: 404 model not found") == "permanent"
    # transitoires ou inconnus : on réessaie
    assert classify_failure('Error: Bad Request: {"model":"big-pickle"}') is None
    assert classify_failure("Unexpected server error. Check server logs") is None
    assert classify_failure("AI_APICallError: Upstream authentication failed after self-healing retry.") is None
    assert classify_failure("Tests: 404 passed, 404 total") is None   # nombre isolé : pas un code HTTP
    assert classify_failure("") is None


def test_rate_limit_stops_after_the_first_attempt(tmp_path, monkeypatch):
    code, calls = _run(tmp_path, monkeypatch, ["Error: 429 Too Many Requests\n"])
    assert code == 1 and calls == 1


def test_permanent_errors_are_not_retried(tmp_path, monkeypatch):
    for text in ("Error: OpenCode 1.18.0 or newer is required to use the free tier\n",
                 "AI_APICallError: Unauthorized (401)\n", "Error: model not found: x/y\n"):
        _, calls = _run(tmp_path, monkeypatch, [text])
        assert calls == 1, text


def test_intermittent_bad_request_and_server_errors_are_still_retried(tmp_path, monkeypatch):
    code, calls = _run(tmp_path, monkeypatch, ['Error: Bad Request: {"model":"big-pickle"}\n', "OK\n"])
    assert code == 0 and calls == 2
    _, calls = _run(tmp_path, monkeypatch, ["Unexpected server error\n"])
    assert calls == 3


def test_a_rate_limit_after_a_transient_error_still_stops(tmp_path, monkeypatch):
    code, calls = _run(tmp_path, monkeypatch, ["Unexpected server error\n", "Error: 429 rate limit\n"])
    assert code == 1 and calls == 2


def test_timeouts_are_still_retried(tmp_path, monkeypatch):
    _, calls = _run(tmp_path, monkeypatch, ["lent\n"], tries=2, raise_timeout=True)
    assert calls == 2


def test_fail_fast_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_FAIL_FAST", "false")
    _, calls = _run(tmp_path, monkeypatch, ["Error: 429 Too Many Requests\n"])
    assert calls == 3
