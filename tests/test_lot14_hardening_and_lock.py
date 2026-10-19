"""Lot 14 : conteneur durci (--read-only, --cap-drop=ALL, no-new-privileges) et lockfile npm."""
from __future__ import annotations

import json
import re
from pathlib import Path

from opencode_pipeline.config_check import check_container_hardening
from opencode_pipeline.hardening import container_hardening

ROOT = Path(__file__).resolve().parent.parent
NPM_TOOLS = ROOT / "docker" / "npm-tools"

STATUS_DEFAULT = "Name:\tpython3\nNoNewPrivs:\t0\nCapEff:\t0000000000000000\nCapBnd:\t00000000a80425fb\n"
STATUS_HARD = "Name:\tpython3\nNoNewPrivs:\t1\nCapEff:\t0000000000000000\nCapBnd:\t0000000000000000\n"
MOUNT_RW = ("600 500 0:52 / / rw,relatime master:1 - overlay overlay rw,lowerdir=/x\n"
            "601 600 0:53 / /proc rw,nosuid,nodev - proc proc rw\n")
MOUNT_RO = MOUNT_RW.replace("/ / rw,relatime", "/ / ro,relatime")


def _hardening(results):
    return [r for r in results if r.label.startswith("Conteneur durci")]


def _text(*parts):
    path = ROOT.joinpath(*parts)
    return path.read_text(encoding="utf-8") if path.exists() else None


def test_default_docker_run_is_not_hardened():
    assert container_hardening(STATUS_DEFAULT, MOUNT_RW) == {
        "read_only_root": False, "no_capabilities": False, "no_new_privileges": False,
    }


def test_hardened_container_is_recognized():
    assert all(container_hardening(STATUS_HARD, MOUNT_RO).values())


def test_hardening_is_unknown_without_proc():
    assert set(container_hardening("", "").values()) == {None}


def test_check_lists_the_missing_flags_without_failing_the_run():
    res = _hardening(check_container_hardening(status=STATUS_DEFAULT, mountinfo=MOUNT_RO))
    assert len(res) == 1 and not res[0].ok and not res[0].critical
    assert "--cap-drop=ALL" in res[0].detail and "no-new-privileges" in res[0].detail
    assert "--read-only" not in res[0].detail


def test_check_ok_when_hardened():
    assert _hardening(check_container_hardening(status=STATUS_HARD, mountinfo=MOUNT_RO))[0].ok


def test_writability_checks_are_critical_and_hardening_skipped_without_proc():
    res = check_container_hardening(status="", mountinfo="")
    assert not _hardening(res)
    assert len(res) == 2 and all(r.critical for r in res)


def test_lockfile_matches_package_json():
    pkg, lock = _text("docker", "npm-tools", "package.json"), _text("docker", "npm-tools", "package-lock.json")
    if pkg is None or lock is None:   # image de test : docker/ n'y est pas copié
        return
    deps, locked = json.loads(pkg)["dependencies"], json.loads(lock)
    assert locked["lockfileVersion"] == 3
    assert locked["packages"][""]["dependencies"] == deps
    for name, version in deps.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), "versions exactes seulement"
        assert locked["packages"]["node_modules/" + name]["version"] == version


def test_every_locked_package_comes_from_the_registry_with_an_integrity():
    lock = _text("docker", "npm-tools", "package-lock.json")
    if lock is None:
        return
    for path, entry in json.loads(lock)["packages"].items():
        if path:
            assert entry["resolved"].startswith("https://registry.npmjs.org/"), path
            assert entry["integrity"].startswith(("sha512-", "sha1-")), path


def test_dockerfile_args_match_the_lockfile_and_npm_ci_is_used():
    df, lock = _text("Dockerfile"), _text("docker", "npm-tools", "package-lock.json")
    if df is None or lock is None:
        return
    packages = json.loads(lock)["packages"]
    for name, prefix in (("opencode-ai", "OPENCODE_AI"), ("ecc-universal", "ECC"), ("ecc-agentshield", "AGENTSHIELD")):
        entry = packages["node_modules/" + name]
        assert re.search(rf"^ARG {prefix}_VERSION={re.escape(entry['version'])}$", df, re.M), name
        assert f"ARG {prefix}_SHA512={entry['integrity']}\n" in df, name
    assert "npm ci --omit=dev --ignore-scripts" in df and "npm rebuild opencode-ai" in df
    assert "npm install -g" not in df and "npm-verified-install" not in df


def test_makefile_applies_the_hardening_flags():
    mk = _text("Makefile")
    if mk is None:
        return
    for flag in ("--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--tmpfs /tmp", "--tmpfs /home/node"):
        assert flag in mk, flag
    assert re.search(r"^smoke:.*\n\tdocker run --rm \$\(HARDEN\)", mk, re.M)
