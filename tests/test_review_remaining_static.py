"""Régressions pour les cinq constats de la revue (R-06 à R-10)."""
from __future__ import annotations

import importlib.util
from pathlib import Path


from opencode_pipeline import config_check
from opencode_pipeline.ecc_integrity import _ecc_tree_hashes

ROOT = Path(__file__).resolve().parents[1]


def _pin_validator():
    spec = importlib.util.spec_from_file_location("image_pins", ROOT / "scripts/check_image_pins.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.check_image_pins


def test_image_pins_reject_floating_and_missing_references():
    check = _pin_validator()
    assert set(check({})) == {
        "OMNIROUTE_IMAGE", "OMNIROUTE_REDIS_IMAGE", "OMNIROUTE_RELAY_NGINX_IMAGE",
    }
    config = {key: "nginx:1.27-alpine" for key in check({})}
    assert set(check(config)) == set(config)
    config = {key: f"registry.example/image@sha256:{'a' * 64}" for key in config}
    assert check(config) == []
    assert check(config, scanner=True) == ["SCANNER_BASE_IMAGE"]
    config["SCANNER_BASE_IMAGE"] = f"python:3.13-slim@sha256:{'9' * 64}"
    assert check(config, scanner=True) == []
    config["OMNIROUTE_IMAGE"] = f"img@sha256:{'z' * 64}"
    assert check(config) == ["OMNIROUTE_IMAGE"]


def test_relay_base_can_be_pinned_without_forcing_pull():
    dockerfile = (ROOT / "config/relay/Dockerfile").read_text()
    compose = (ROOT / "docker-compose.omniroute-dashboard.yml").read_text()
    assert "ARG NGINX_BASE_IMAGE=nginx:1.27-alpine" in dockerfile
    assert "FROM ${NGINX_BASE_IMAGE}" in dockerfile
    assert "NGINX_BASE_IMAGE: ${OMNIROUTE_RELAY_NGINX_IMAGE:-nginx:1.27-alpine}" in compose
    assert "      pull: false" in compose


def test_local_backup_excluded_from_git_and_docker_context():
    assert not (ROOT / "docker-compose.omniroute.yml.bak").exists()
    for file in (".gitignore", ".dockerignore", "Dockerfile.test.dockerignore"):
        assert "*.bak" in (ROOT / file).read_text()


def test_documented_compose_commands_include_required_agent_and_dashboard():
    docs = (ROOT / "OMNIROUTE.md").read_text()
    # Ne comparer que les commandes concrètes (pas les descriptions du Makefile).
    for line in docs.splitlines():
        if line.startswith("docker compose -f docker-compose.egress.yml") and "omniroute.yml" in line:
            assert "-f docker-compose.agent.yml" in line
            assert "-f docker-compose.omniroute-dashboard.yml" in line


def test_ecc_hashes_module_preserves_behavior_and_limits(tmp_path, monkeypatch):
    from opencode_pipeline import ecc_integrity
    # Compatibilité: les anciens imports fonctionnent toujours.
    assert config_check._ecc_tree_hashes is _ecc_tree_hashes
    (tmp_path / "tiny.txt").write_bytes(b"ok")
    (tmp_path / "large.txt").write_bytes(b"12345")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "tiny.txt")
    monkeypatch.setattr(ecc_integrity, "_ECC_INTEGRITY_MAX_BYTES", 4)
    result = _ecc_tree_hashes(tmp_path)
    assert result["large.txt"] == "<volumineux>"
    assert len(result["tiny.txt"]) == 64
    assert "alias.txt" not in result
    monkeypatch.setattr(ecc_integrity, "_ECC_INTEGRITY_MAX_FILES", 1)
    assert len(_ecc_tree_hashes(tmp_path)) == 1


def test_opt_in_docker_runtime_test_is_never_enabled_by_default():
    tests = (ROOT / "tests/test_omniroute_relay_runtime.py").read_text()
    assert 'OPENCODE_RELAY_DOCKER_TEST' in tests
    assert 'OMNIROUTE_RELAY_TEST_IMAGE' in tests
    assert '"--pull", "never"' in tests
    assert '"docker", "pull"' not in tests
