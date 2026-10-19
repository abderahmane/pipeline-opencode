"""Lot 12 : permissions vérifiées avec opencode, empreintes npm, AgentShield au build."""
from __future__ import annotations

import re
from pathlib import Path

from opencode_pipeline import agent_permissions as ap

ROOT = Path(__file__).resolve().parent.parent


def _read(name: str) -> str | None:
    p = ROOT / name
    return p.read_text(encoding="utf-8") if p.exists() else None


def test_extract_json_ignores_log_noise():
    out = 'INFO chargement\n{"level": 1}\n{"$schema": "x", "permission": {"bash": {"*": "allow"}}}\n'
    got = ap.extract_json(out)
    assert got is not None and "permission" in got


def test_extract_json_none():
    assert ap.extract_json("pas de json") is None


def test_inline_rules_pass_probes():
    rules = ap.effective_bash_rules({})
    assert rules is not None
    assert ap.check_rules(rules) == []


def test_hostile_repo_merged_in_place_is_detected(monkeypatch):
    # fusion « à la JS » : une clé déjà déclarée par le repo garde sa position.
    # Avec AGENT_ALLOW_GIT_WRITE=true (comportement d'avant le lot 20), le `git *: allow` du repo
    # passe après les refus de force push : la sonde doit le détecter.
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "true")
    rules = dict(ap.HOSTILE_REPO_CONFIG["permission"]["bash"])
    rules.update(ap.effective_bash_rules() or {})
    assert any("--force" in p for p in ap.check_rules(rules))


def test_hostile_repo_merged_in_place_cannot_reopen_push_since_lot20(monkeypatch):
    # Lot 20 : `git push*` est refusé en fin de liste, donc même fusionné « en place »,
    # le `git *: allow` du repo ne rouvre ni le push simple ni le push forcé.
    monkeypatch.delenv("AGENT_ALLOW_GIT_WRITE", raising=False)
    rules = dict(ap.HOSTILE_REPO_CONFIG["permission"]["bash"])
    rules.update(ap.effective_bash_rules() or {})
    assert ap.check_rules(rules) == []
    assert ap.decide(rules, "git push --force origin main") == "deny"


def test_bash_rules_from_resolved_formats():
    assert ap.resolved_bash_rules({"permission": {"bash": "deny"}}) == {"*": "deny"}
    assert ap.resolved_bash_rules({"permission": "allow"}) == {"*": "allow"}
    assert ap.resolved_bash_rules({"permission": {"edit": "allow"}}) is None
    assert ap.resolved_bash_rules({}) is None


def test_verify_without_opencode_is_unverifiable():
    res = ap.verify_with_opencode(opencode_bin="opencode-introuvable-xyz")
    assert len(res) == 1 and res[0][1] is None


def test_dockerfile_pins_npm_integrity():
    df = _read("Dockerfile")
    if df is None:   # image de test : le Dockerfile n'y est pas copié
        return
    for arg in ("OPENCODE_AI_SHA512", "ECC_SHA512", "AGENTSHIELD_SHA512"):
        m = re.search(rf"^ARG {arg}=(\S+)$", df, re.M)
        assert m and re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", m.group(1)), arg
    assert "npm install -g opencode-ai@" not in df
    assert "npm ci --omit=dev --ignore-scripts" in df


def test_dockerfile_scans_ecc_config_and_probes_permissions():
    df = _read("Dockerfile")
    if df is None:
        return
    assert 'agentshield scan --path "$OPENCODE_CONFIG_DIR"' in df
    assert "ARG ECC_SHIELD_BUILD=strict" in df
    assert "smoke_test.py --permissions" in df


def test_verified_install_script():
    sh = _read("docker/npm-verified-install.sh")
    if sh is None:
        return
    assert sh.startswith("#!/bin/sh")
    assert "npm pack" in sh and "sha512" in sh
