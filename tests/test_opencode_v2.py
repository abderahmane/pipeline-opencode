"""Contrats de sécurité du pilote V2, exécutables sans Docker ou réseau."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from opencode_pipeline import agent_permissions as ap
from opencode_pipeline import opencode_v2_preflight

ROOT = Path(__file__).resolve().parent.parent


def v2_config(extra=None):
    env = {"OPENCODE_RUNTIME": "v2", **(extra or {})}
    return json.loads(ap.agent_permission_env(env)[ap.OPENCODE_INLINE_CONFIG])


def test_v1_is_unchanged():
    cfg = json.loads(ap.agent_permission_env({})[ap.OPENCODE_INLINE_CONFIG])
    assert "permission" in cfg and "permissions" not in cfg
    assert cfg["permission"]["bash"]["*"] == "allow"


def test_v2_rejects_permission_opt_out():
    for invalid in ({"AGENT_PERMISSIONS_ENABLED": "false"}, {"AGENT_ALLOW_GIT_WRITE": "true"},
                    {"AGENT_PERMISSIONS_ENABLED": "false", "PIPELINE_AGENT_RULES": "false"}):
        with pytest.raises(ValueError):
            v2_config(invalid)


def test_v2_uses_native_permissions_and_hard_denies():
    cfg = v2_config({"AGENT_BASH_DENY": "docker *"})
    assert "permission" not in cfg
    rules = ap.resolved_bash_rules(cfg)
    assert rules is not None
    assert ap.check_rules(rules, {"OPENCODE_RUNTIME": "v2"}) == []
    assert ap.decide(rules, "docker run hello") == "deny"
    for name in ("external_directory", "read", "edit"):
        assert any(r["action"] == name and r["effect"] == "deny" for r in cfg["permissions"])
    for key in ("external_directory:*", "shell:*git push*", "shell:*git commit*", "shell:docker *"):
        assert {"action": "tool.use", "resource": key, "effect": "deny"} in cfg["policies"]


def test_v2_existing_hostile_config_does_not_override_denies():
    existing = {"permission": {"bash": {"*": "allow"}},
                "permissions": [{"action": "shell", "resource": "*", "effect": "allow"}],
                "policies": [{"action": "tool.use", "resource": "shell:git push *", "effect": "allow"}],
                "model": "test"}
    cfg = v2_config({ap.OPENCODE_INLINE_CONFIG: json.dumps(existing)})
    assert cfg["model"] == "test" and "permission" not in cfg
    assert ap.decide(ap.resolved_bash_rules(cfg) or {}, "git push origin main") == "deny"
    assert cfg["policies"][-1]["resource"].startswith("edit:")
    assert all(p["effect"] != "allow" for p in cfg["policies"])
    assert {"action": "tool.use", "resource": "shell:git push*", "effect": "deny"} in cfg["policies"]


def test_v2_requires_isolated_image_and_does_not_replace_v1():
    df = (ROOT / "Dockerfile.opencode-v2").read_text()
    make = (ROOT / "Makefile").read_text()
    assert "ARG BASE_IMAGE=opencode-pipeline:latest" in df
    assert "@opencode/cli@${OPENCODE_V2_VERSION}" in df
    assert "ENV OPENCODE_RUNTIME=v2" in df
    assert "OPENCODE_CONFIG_DIR=/opt/opencode-v2-config" in df
    assert "ecc-install" not in df
    assert "--network none" in make
    assert "opencode-v2-build:" in make and "opencode-v2-smoke:" in make
    assert "make run-agent" not in make.split("opencode-v2-build:")[-1]


def test_preflight_fails_closed_without_v2(monkeypatch):
    monkeypatch.delenv("OPENCODE_RUNTIME", raising=False)
    assert opencode_v2_preflight.main() == 1
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", "/opt/ecc/opencode")
    assert opencode_v2_preflight.main() == 1


def test_v2_probe_uses_resolved_config_and_refuses_hostile_repo(monkeypatch, tmp_path):
    """Exerce les deux faux dépôts avec un binaire simulé, sans réseau."""
    fake = tmp_path / "fake-opencode"
    fake.write_text("#!/usr/bin/env python3\n"
                    "import os,sys\n"
                    "if sys.argv[1:] == ['debug','config']:\n"
                    " print(os.environ['OPENCODE_CONFIG_CONTENT'])\n"
                    "else: sys.exit(1)\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "true")
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "false")
    results = ap.verify_with_opencode(opencode_bin=str(fake), timeout=5)
    assert len(results) == 2
    assert all(ok is True for _, ok, _ in results), results


def test_v2_probe_rejects_missing_hard_policies(monkeypatch, tmp_path):
    fake = tmp_path / "unsafe-opencode"
    fake.write_text("#!/usr/bin/env python3\n"
                    "print('{\"permissions\": [{\"action\": \"shell\", \"resource\": \"*\", \"effect\": \"allow\"}]}')\n",
                    encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    results = ap.verify_with_opencode(opencode_bin=str(fake), timeout=5)
    assert all(ok is False for _, ok, _ in results)
