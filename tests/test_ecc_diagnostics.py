"""Diagnostic des échecs ECC : rapport AgentShield avec caractères de contrôle, raison dans les notes."""
from __future__ import annotations

import json

from opencode_pipeline.agentshield import parse_report
from opencode_pipeline.ecc import _failure_reason


def test_parse_report_accepts_raw_control_characters_in_strings():
    raw = '{"findings": [{"severity": "high", "evidence": "ligne1\nligne2\tfin"}], "summary": {"high": 1}}'
    try:
        json.loads(raw)
        raise AssertionError("le mode strict aurait dû refuser ce JSON")
    except json.JSONDecodeError:
        pass
    report = parse_report("banner\n" + raw)
    assert report is not None and report["summary"]["high"] == 1


def test_parse_report_still_rejects_non_reports():
    assert parse_report("pas du json") is None
    assert parse_report('{"autre": 1}') is None


def test_failure_reason_is_readable():
    assert "180" in _failure_reason(124, 180)
    assert "authentification" in _failure_reason(75, 180)
    assert "137" in _failure_reason(137, 180)
