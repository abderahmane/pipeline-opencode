"""Erreur « Upstream authentication failed » : 2 essais au total, puis arrêt (exit 75)."""
from __future__ import annotations

import subprocess

from opencode_pipeline import opencode_runner as runner

ERR = "AI_APICallError: Upstream authentication failed after self-healing retry.\n"


def _fake(outputs, calls):
    def fake(cmd, **kw):
        calls.append(cmd)
        kw["stdout"].write(outputs[min(len(calls), len(outputs)) - 1])
        return subprocess.CompletedProcess(cmd, 0)  # opencode sort en 0 malgré l'erreur
    return fake


def _run(tmp_path, monkeypatch, outputs, tries=2):
    calls: list = []
    monkeypatch.setattr(runner, "_run_ai", _fake(outputs, calls))
    monkeypatch.setattr(runner.time, "sleep", lambda s: None)
    code, out = runner.run_task(tmp_path, "salut", "m", 30, tmp_path / "l.log", max_tries=tries, retry_wait=0)
    return code, out, calls


def test_stops_after_max_tries(tmp_path, monkeypatch):
    code, _, calls = _run(tmp_path, monkeypatch, [ERR])
    assert code == runner.EXIT_UPSTREAM_AUTH and len(calls) == 2


def test_recovers_on_second_try(tmp_path, monkeypatch):
    code, out, calls = _run(tmp_path, monkeypatch, [ERR, "Bonjour\n"])
    assert code == 0 and len(calls) == 2 and "Bonjour" in out


def test_no_retry_when_ok(tmp_path, monkeypatch):
    code, _, calls = _run(tmp_path, monkeypatch, ["Bonjour\n"])
    assert code == 0 and len(calls) == 1
