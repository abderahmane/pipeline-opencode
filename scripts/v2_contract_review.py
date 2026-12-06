#!/usr/bin/env python3
"""Review WP1 evidence; deliberately not a run admission or promotion gate."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

from opencode_pipeline import ecc_v2 as ecc
from opencode_pipeline import native_v2 as native
from opencode_pipeline.v2_contract import inspect, parse_json

NAMES = {"image-id.txt", "inputs.sha256", "contract.json", "exit-code.txt", "SHA256SUMS"}
ROOT = Path(__file__).resolve().parents[1]
# Only this exact, previously received WP1 archive may use the immutable
# historical input copies. New captures must match the current sources.
WP1_ARCHIVE_SHA256 = "454fcd4a6d02f705b533a0bf24fc4f5eb6d46ac4d7b1a3bf975b8f66095374aa"
WP1_INPUTS = "docs/v2/evidence/lot9/2026-12-05/wp1-inputs"
ENV = {"OPENCODE_RUNTIME": "v2", "AGENT_PERMISSIONS_ENABLED": "true", "AGENT_ALLOW_GIT_WRITE": "false"}


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def manifest(raw: bytes) -> dict[str, str]:
    result = {}
    for line in raw.decode("ascii").splitlines():
        digest, name = line.split(maxsplit=1)
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest) or name in result:
            raise ValueError("manifest-invalid")
        result[name] = digest
    return result


def read_capture(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    data: dict[str, bytes] = {}
    with path.open("rb") as stream:
        raw_archive = stream.read(16 * 1024 * 1024 + 1)
    if len(raw_archive) > 16 * 1024 * 1024:
        raise ValueError("archive-too-large")
    archive_sha = sha(raw_archive)
    with tarfile.open(fileobj=io.BytesIO(raw_archive), mode="r:gz") as archive:
        for member in archive:
            name = member.name.removeprefix("./")
            if member.isdir() and name in ("", "."):
                continue
            if not member.isfile() or name not in NAMES or name in data or member.size > 8 * 1024 * 1024:
                raise ValueError("archive-member-invalid")
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError("archive-member-missing")
            data[name] = stream.read()
    if set(data) != NAMES or manifest(data["SHA256SUMS"]) != {name: sha(data[name]) for name in NAMES - {"SHA256SUMS"}}:
        raise ValueError("archive-manifest-mismatch")
    inputs = manifest(data["inputs.sha256"])
    required = {"scripts/v2_wire_probe.py", "scripts/v2_contract_capture.py", "docker/npm-tools-v2/package-lock.json"}
    if set(inputs) != required:
        raise ValueError("capture-input-mismatch")
    current_match = all(sha((ROOT / name).read_bytes()) == inputs[name] for name in required)
    if not current_match:
        if archive_sha != WP1_ARCHIVE_SHA256 or not all(
            sha((ROOT / WP1_INPUTS / (Path(name).name + ".txt")).read_bytes()) == inputs[name] for name in required
        ):
            raise ValueError("capture-input-mismatch")
    capture = parse_json(data["contract.json"])
    if not isinstance(capture, dict) or capture.get("schema") != "v2-contract-capture/1":
        raise ValueError("capture-schema")
    return capture, {"image_id_reported": data["image-id.txt"].decode().strip(),
                     "capture_exit": int(data["exit-code.txt"]), "manifest_verified": True,
                     "inputs_verified": True, "archive_sha256": archive_sha,
                     "inputs_scope": "current" if current_match else "historical-wp1-only",
                     "current_inputs_match": current_match}


def review(path: Path) -> dict[str, Any]:
    capture, provenance = read_capture(path)
    records = capture.get("configurations")
    labels = (ecc.READONLY, ecc.WRITER, *native.PROBE_PHASES)
    expected_cases = {(label, variant) for label in labels for variant in ("clean", "hostile")}
    if not isinstance(records, list) or len(records) != 8 or {(r["label"], r["variant"]) for r in records} != expected_cases:
        raise ValueError("case-inventory")
    reports = []
    for case in records:
        label, variant = case["label"], case["variant"]
        expected = native.native_config(label, ENV) if label in native.PROBE_PHASES else ecc.profile_config(label, ENV)
        # Trusted deployment path, not imported from the submitted fixture.
        expected["instructions"] = ["/app/opencode_pipeline/agent_rules.md"]
        if expected != case["expected"]:
            raise ValueError("capture-expected-mismatch")
        paths = {"<run-root>/config"}
        if variant == "hostile":
            paths.add("<run-root>/repo/opencode.json")
        observations = case["observations"]
        values = [observations[k].get("value") if observations[k].get("ok") is True else None
                  for k in ("config", "agents", "provider")]
        result = inspect(*values, expected, allowed_paths=frozenset(paths), required_paths=frozenset(paths))
        reports.append({"label": label, "variant": variant, **result})
    return {"schema": "v2-contract-review/1", "provenance": provenance,
            "capture_ok": capture.get("capture_ok") is True,
            "structural_fields_ok": sum(r["structural_fields_ok"] for r in reports),
            "cases": reports, "qualified": False, "pilot_only": True, "production_ready": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(review(args.archive), indent=2, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        print(json.dumps({"refused": type(exc).__name__, "qualified": False}))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
