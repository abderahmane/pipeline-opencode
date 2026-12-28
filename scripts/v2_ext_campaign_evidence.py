"""Collect exact GitHub campaign evidence; offline only, never release admission."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

FILES = {
    "offline": (
        "v3.xml",
        "v3-regression/result.json",
        "v3-ruff.txt",
        "v3-mypy-historical.txt",
        "v3-mypy-imports.txt",
        "v3-ecc-node.txt",
        "v3-ecc-inventory.json",
        "v3-native-direct-profile.json",
    ),
    "native": (
        "summary.json",
        "ecc-source-tests.xml",
        "ecc-vault-tests.txt",
        "native/report.json",
        "image-build.log",
    ),
}
MAX_BYTES = 32 * 1024 * 1024


def raw(root: Path, name: str) -> bytes:
    path = root / name
    if not path.is_file() or path.resolve() != path.absolute():
        raise ValueError("missing or linked campaign evidence")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError("invalid campaign evidence size")
    return data


def obj(root: Path, name: str) -> dict[str, Any]:
    result = json.loads(raw(root, name))
    if not isinstance(result, dict):
        raise ValueError("campaign evidence must be an object")
    return result


def identity() -> dict[str, str]:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], check=True, capture_output=True, text=True, timeout=20
        ).stdout.strip()

    row = {
        "commit": git("rev-parse", "HEAD"),
        "tree": git("rev-parse", "HEAD^{tree}"),
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
    }
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or row["commit"] != os.environ.get("GITHUB_SHA")
        or not all(re.fullmatch("[0-9a-f]{40}", row[k]) for k in ("commit", "tree"))
        or not all(
            re.fullmatch("[1-9][0-9]{0,19}", row[k]) for k in ("run_id", "run_attempt")
        )
        or git("status", "--porcelain", "--untracked-files=normal")
    ):
        raise ValueError("unverified CI checkout identity")
    return row


def xml_counts(root: Path, name: str) -> dict[str, int]:
    rows = ET.fromstring(raw(root, name)).findall(".//testcase")
    if not rows:
        raise ValueError("empty JUnit evidence")
    counts = {"total": len(rows), "failures": 0, "errors": 0, "skipped": 0}
    for row in rows:
        for element, key in (
            ("failure", "failures"),
            ("error", "errors"),
            ("skipped", "skipped"),
        ):
            counts[key] += int(row.find(element) is not None)
    if counts["failures"] or counts["errors"] or counts["total"] == counts["skipped"]:
        raise ValueError("JUnit qualification not passed")
    return counts


def validate(root: Path, stage: str, current: dict[str, str]) -> dict[str, Any]:
    if stage == "offline":
        result = obj(root, "v3-regression/result.json")
        if (
            result.get("schema") != "v2-ci-regression/1"
            or result.get("reason") != "pytest-exited"
            or any(
                type(result.get(k)) is not int or result[k] != 0
                for k in ("exit", "worker_exit", "session_exit")
            )
            or result.get("cleanup_complete") is not True
            or result.get("descendants_before_cleanup") != []
        ):
            raise ValueError("regression supervisor did not pass")
        counts = xml_counts(root, "v3.xml")
        for name in ("v3-mypy-historical.txt", "v3-mypy-imports.txt"):
            if not re.search(
                rb"^Success: no issues found in [1-9][0-9]* source files?\s*$",
                raw(root, name),
                re.MULTILINE,
            ):
                raise ValueError("missing successful mypy evidence")
        if b"All checks passed!" not in raw(root, "v3-ruff.txt"):
            raise ValueError("missing successful Ruff evidence")
        node = raw(root, "v3-ecc-node.txt")
        if not re.search(rb"^# fail 0\r?$", node, re.MULTILINE) or not re.search(
            rb"^# pass [1-9][0-9]*\r?$", node, re.MULTILINE
        ):
            raise ValueError("node evidence failed")
        profile = obj(root, "v3-native-direct-profile.json")
        if (
            profile.get("free_proven") is not False
            or profile.get("production_ready") is not False
        ):
            raise ValueError("offline profile cannot certify LIVE")
        return {"junit": counts}
    summary = obj(root, "summary.json")
    if (
        summary.get("status") != "PASS_OFFLINE_SYNTHETIC_NATIVE"
        or summary.get("phase") != "complete"
        or summary.get("tree") != current["tree"]
        or summary.get("synthetic") is not True
        or any(
            summary.get(k) is not False
            for k in (
                "production_ready",
                "free_proven",
                "published",
                "real_provider_qualified",
                "original_plugins_qualified",
                "cross_runner_live_qualified",
            )
        )
        or summary.get("source_python_tests") != 5
        or summary.get("source_vault_tests") != 3
        or summary.get("native_cases") != 59
    ):
        raise ValueError("native campaign not passed")
    counts = xml_counts(root, "ecc-source-tests.xml")
    if counts["total"] != 5 or counts["skipped"] != 0:
        raise ValueError("native sources not fully tested")
    vault = raw(root, "ecc-vault-tests.txt")
    if not all(
        re.search(pattern, vault, re.MULTILINE)
        for pattern in (
            rb"^# tests 3\r?$",
            rb"^# pass 3\r?$",
            rb"^# fail 0\r?$",
            rb"^# skipped 0\r?$",
        )
    ):
        raise ValueError("native vault tests not passed")
    matrix = obj(root, "native/report.json")
    cases = matrix.get("cases")
    if (
        matrix.get("status") != "PASS_SYNTHETIC_NATIVE"
        or matrix.get("passed") != 59
        or not isinstance(cases, list)
        or len(cases) != 59
        or any(
            not isinstance(c, dict)
            or c.get("status") != "PASS"
            or not isinstance(c.get("case"), str)
            or not c["case"]
            for c in cases
        )
        or len({c["case"] for c in cases}) != 59
    ):
        raise ValueError("native matrix not passed")
    return {"native_cases": 59, "original_source_tests": counts, "vault_tests": 3}


def evidence(root: Path, stage: str, current: dict[str, str]) -> dict[str, Any]:
    return {
        "schema": "v3-campaign-stage/1",
        "stage": stage,
        **current,
        "results": validate(root, stage, current),
        "sha256": {
            name: hashlib.sha256(raw(root, name)).hexdigest() for name in FILES[stage]
        },
    }


def verify(offline: Path, native: Path, current: dict[str, str]) -> dict[str, Any]:
    for stage, root in (("offline", offline), ("native", native)):
        if obj(root, f"v3-{stage}-evidence.json") != evidence(root, stage, current):
            raise ValueError("campaign evidence mismatch")
    return {
        "schema": "v3-campaign/1",
        **current,
        "status": "PASS_OFFLINE_SYNTHETIC_ONLY",
        "offline": obj(offline, "v3-offline-evidence.json"),
        "native": obj(native, "v3-native-evidence.json"),
        "production_ready": False,
        "publication_authorized": False,
        "real_provider_qualified": False,
        "remaining": [
            "provider_zero_spend",
            "real_issue_end_to_end",
            "complete_runner_integration",
            "complete_configurability",
            "independent_claude_review",
            "operator_release_decision",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    seal = sub.add_parser("seal")
    seal.add_argument("--stage", choices=tuple(FILES), required=True)
    seal.add_argument("--root", type=Path, required=True)
    check = sub.add_parser("verify")
    for cmd in (seal, check):
        cmd.add_argument("--out", type=Path, required=True)
    check.add_argument("--offline", type=Path, required=True)
    check.add_argument("--native", type=Path, required=True)
    args = parser.parse_args()
    try:
        current = identity()
        result = (
            evidence(args.root, args.stage, current)
            if args.action == "seal"
            else verify(args.offline, args.native, current)
        )
        with args.out.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, sort_keys=True, indent=2)
        return 0
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        ET.ParseError,
        subprocess.SubprocessError,
    ):
        print(json.dumps({"status": "BLOCKED", "production_ready": False}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
