"""Lot 11 : AgentShield dans le récap Telegram, --history et --stats ; fichiers de l'image de test."""
from __future__ import annotations

from pathlib import Path

import pytest

from opencode_pipeline.agentshield import (
    ShieldOutcome,
    shield_history,
    shield_summary_line,
)
from opencode_pipeline.history import compute_stats

ROOT = Path(__file__).resolve().parent.parent


def test_shield_history_and_summary():
    scans = {
        "a": ShieldOutcome(critical=1, high=2, scanned=True, blocked="x"),
        "b": ShieldOutcome(scanned=True),
        "c": ShieldOutcome(note="impossible"),
        "d": None,
    }
    assert shield_history(scans) == {"scanned": 2, "unavailable": 1, "critical": 1, "high": 2, "blocked": 1}
    line = shield_summary_line(scans)
    assert line.startswith("⛔") and "2 repo(s) scanné(s)" in line and "1 repo(s) bloqué(s)" in line


def test_shield_summary_is_silent_when_agentshield_did_not_run():
    assert shield_history({}) is None and shield_history({"a": None}) is None
    assert shield_summary_line(None) is None


def test_clean_scan_uses_the_shield_icon():
    assert shield_summary_line({"a": ShieldOutcome(scanned=True)}).startswith("🛡️")


def test_compute_stats_totals_agentshield():
    records = [
        {"outcome": "completed", "agentshield": {"scanned": 1, "critical": 2, "high": 1, "blocked": 1}},
        {"outcome": "completed", "agentshield": {"scanned": 1, "critical": 0, "high": 3, "blocked": 0}},
        {"outcome": "completed"},
    ]
    stats = compute_stats(records)
    assert (stats["shield_runs"], stats["total_shield_critical"], stats["total_shield_high"],
            stats["total_shield_blocked"]) == (2, 2, 4, 1)
    assert compute_stats([])["shield_runs"] == 0


def _active_lines(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


def test_test_image_context_keeps_tests_but_not_secrets():
    ignore = ROOT / "Dockerfile.test.dockerignore"
    if not ignore.exists():
        pytest.skip("fichiers Docker absents (tests lancés dans l'image)")
    lines = _active_lines(ignore)
    assert ".env" in lines and "*.key" in lines and "*.pem" in lines
    assert not {"tests/", "pytest.ini", "mypy.ini", "requirements-dev.txt"} & set(lines)
    assert "tests/" in _active_lines(ROOT / ".dockerignore")


def test_dockerfile_test_installs_dev_deps_and_runs_pytest_and_mypy():
    dockerfile = ROOT / "Dockerfile.test"
    if not dockerfile.exists():
        pytest.skip("fichiers Docker absents (tests lancés dans l'image)")
    text = dockerfile.read_text()
    assert "requirements-dev.txt" in text and "COPY tests/" in text
    assert "pytest" in text and "mypy" in text and "USER node" in text
