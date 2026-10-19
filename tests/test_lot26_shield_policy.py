"""Lot 26 : pas d'exception globale, erreurs et critiques réelles toujours bloquantes."""
import base64
import copy
import json
from pathlib import Path

import pytest

from opencode_pipeline import shield_policy as policy

ROOT = Path(__file__).resolve().parent.parent


def setup_files(tmp_path):
    root = tmp_path / "ecc"
    root.mkdir()
    encoded = base64.b64encode(bytes(range(64))).decode("ascii")
    lock = {"lockfileVersion": 3, "packages": {
        "node_modules/example": {"version": "1.0.0", "integrity": "sha512-" + encoded},
    }}
    text = json.dumps(lock, indent=2) + "\n"
    (root / "package-lock.json").write_text(text, encoding="utf-8")
    reference = tmp_path / "reference.json"
    reference.write_text(text, encoding="utf-8")
    line = next(number for number, value in enumerate(text.splitlines(), 1) if '"integrity":' in value)
    finding = {
        "id": "secrets-azure-key-100", "severity": "critical", "category": "secrets",
        "title": policy.TITLE, "file": "package-lock.json", "line": line,
        "evidence": encoded[:8] + "..." + encoded[-4:],
        "fix": {"before": encoded, "after": "${AZURE_KEY}", "auto": False},
    }
    return root, reference, finding


def make_report(root, findings):
    summary = {severity: sum(f["severity"] == severity for f in findings)
               for severity in policy.SEVERITIES}
    summary.update(totalFindings=len(findings), filesScanned=1, autoFixable=0)
    return {"targetPath": str(root.resolve()), "summary": summary,
            "findings": findings, "score": {"grade": "D"}}


def test_verified_npm_integrity_is_only_exception_and_raw_unchanged(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    original = make_report(root, [finding])
    snapshot = copy.deepcopy(original)
    code, result = policy.evaluate_build(json.dumps(original), 2, root, reference)
    assert code == 0
    assert result["summary"]["critical"] == 0
    assert result["pipelinePolicy"]["suppressedCount"] == 1
    assert result["pipelinePolicy"]["suppressedFindings"] == [
        {"id": finding["id"], "file": "package-lock.json", "line": finding["line"]}
    ]
    assert "before" not in json.dumps(result["pipelinePolicy"])
    assert result["score"] == original["score"]
    assert "rapport brut" in result["pipelinePolicy"]["scoreBasis"]
    assert original == snapshot


def test_real_secret_in_same_lockfile_still_blocks(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    real = {**finding, "id": "secrets-azure-key-200", "line": 1}
    report = make_report(root, [finding, real])
    code, result = policy.evaluate_build(json.dumps(report), 2, root, reference)
    assert code == 2
    assert result["findings"] == [real]
    assert result["summary"]["critical"] == 1


@pytest.mark.parametrize("key,value", [
    ("category", "hooks"), ("title", "Different secret"), ("severity", "high"),
    ("id", "secrets-other-100"), ("file", "../package-lock.json"),
    ("file", "nested/package-lock.json"), ("line", True), ("line", 9999),
    ("fix", {}), ("fix", {"before": "truncated...=="})
])
def test_unproven_findings_are_never_suppressed(tmp_path, key, value):
    root, reference, finding = setup_files(tmp_path)
    finding[key] = value
    report = make_report(root, [finding])
    code, result = policy.evaluate_build(json.dumps(report), 0 if key == "severity" else 2, root, reference)
    assert result["findings"] == [finding]
    assert result["pipelinePolicy"]["suppressedCount"] == 0
    assert code == (0 if key == "severity" else 2)


def test_changed_lockfile_retains_all_findings(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    path = root / "package-lock.json"
    path.write_text(path.read_text() + " ", encoding="utf-8")
    code, result = policy.evaluate_build(json.dumps(make_report(root, [finding])), 2, root, reference)
    assert code == 2
    assert result["pipelinePolicy"]["suppressedCount"] == 0


def test_missing_reference_does_not_suppress(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    reference.unlink()
    code, result = policy.evaluate_build(json.dumps(make_report(root, [finding])), 2, root, reference)
    assert code == 2
    assert result["pipelinePolicy"]["suppressedCount"] == 0


def test_symlink_lockfile_does_not_suppress(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    path = root / "package-lock.json"
    path.unlink()
    try:
        path.symlink_to(reference)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks non disponibles sur cette plateforme")
    assert policy.verified_integrity_lines(root, reference) == {}
    code, _ = policy.evaluate_build(json.dumps(make_report(root, [finding])), 2, root, reference)
    assert code == 2


@pytest.mark.parametrize("digest", [
    "sha256-" + base64.b64encode(bytes(range(32))).decode("ascii"),
    "sha512-" + base64.b64encode(bytes(range(63))).decode("ascii"),
    "sha512-" + "?" * 86 + "==",
    "sha512-" + base64.b64encode(bytes(range(64))).decode("ascii") + " extra",
])
def test_invalid_or_non_sha512_integrity_not_recognized(tmp_path, digest):
    root, reference, _ = setup_files(tmp_path)
    raw = json.dumps({"lockfileVersion": 3, "packages": {
        "node_modules/example": {"integrity": digest}}}, indent=2)
    (root / "package-lock.json").write_text(raw)
    reference.write_text(raw)
    assert policy.verified_integrity_lines(root, reference) == {}


def test_noncanonical_base64_not_recognized(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    encoded = finding["fix"]["before"]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    altered = encoded[:-3] + alphabet[alphabet.index(encoded[-3]) + 1] + "=="
    assert base64.b64decode(encoded) == base64.b64decode(altered)
    raw = (root / "package-lock.json").read_text().replace(encoded, altered)
    (root / "package-lock.json").write_text(raw)
    reference.write_text(raw)
    assert policy.verified_integrity_lines(root, reference) == {}


def test_integrity_outside_packages_cannot_be_exception(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    raw = json.dumps({"lockfileVersion": 3, "packages": {},
                     "extra": {"integrity": "sha512-" + finding["fix"]["before"]}}, indent=2)
    (root / "package-lock.json").write_text(raw)
    reference.write_text(raw)
    assert policy.verified_integrity_lines(root, reference) == {}


@pytest.mark.parametrize("raw_rc", [1, 124, 127, -1])
def test_scanner_error_cannot_be_validated_even_with_clean_json(tmp_path, raw_rc):
    root, reference, _ = setup_files(tmp_path)
    with pytest.raises(ValueError):
        policy.evaluate_build(json.dumps(make_report(root, [])), raw_rc, root, reference)


@pytest.mark.parametrize("kind", ["truncated", "duplicate", "summary", "target", "files", "unknown"])
def test_malformed_or_inconsistent_report_is_error(tmp_path, kind):
    root, reference, finding = setup_files(tmp_path)
    report = make_report(root, [finding])
    if kind == "summary":
        report["summary"]["critical"] = 0
    elif kind == "target":
        report["targetPath"] = "/other"
    elif kind == "files":
        report["summary"]["filesScanned"] = 0
    elif kind == "unknown":
        report["findings"][0]["severity"] = "unknown"
    raw = json.dumps(report)
    if kind == "truncated":
        raw = raw[:-4]
    elif kind == "duplicate":
        raw = raw.replace('"summary":', '"summary": {}, "summary":', 1)
    with pytest.raises(ValueError):
        policy.evaluate_build(raw, 2, root, reference)


@pytest.mark.parametrize("raw_rc,critical", [(0, True), (2, False)])
def test_exit_code_and_report_must_agree(tmp_path, raw_rc, critical):
    root, reference, finding = setup_files(tmp_path)
    with pytest.raises(ValueError):
        policy.evaluate_build(json.dumps(make_report(root, [finding] if critical else [])),
                              raw_rc, root, reference)


def test_medium_findings_remain_visible(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    medium = {"id": "hooks-x", "severity": "medium", "category": "hooks", "title": "Hook"}
    code, report = policy.evaluate_build(json.dumps(make_report(root, [finding, medium])), 2, root, reference)
    assert code == 0
    assert report["findings"] == [medium]
    assert report["summary"]["medium"] == 1


def test_clean_report_is_accepted(tmp_path):
    root, reference, _ = setup_files(tmp_path)
    code, result = policy.evaluate_build(json.dumps(make_report(root, [])), 0, root, reference)
    assert code == 0
    assert result["pipelinePolicy"]["suppressedCount"] == 0


def test_cli_error_remains_error(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    raw = tmp_path / "raw.json"
    output = tmp_path / "filtered.json"
    raw.write_text(json.dumps(make_report(root, [finding])))
    args = ["--raw", str(raw), "--output", str(output),
            "--root", str(root), "--reference", str(reference), "--scan-rc", "1"]
    assert policy.main(args) == 1
    assert not output.exists()


def test_build_policy_wired_and_lint_is_blocking():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY opencode_pipeline/shield_policy.py /opt/ecc/shield_policy.py" in dockerfile
    assert dockerfile.index("COPY opencode_pipeline/shield_policy.py") < dockerfile.index("python3 /opt/ecc/shield_policy.py")
    assert "agentshield-report.raw.json" in dockerfile
    assert '--scan-rc "$rc" || policy_rc=$?' in dockerfile
    assert 'elif [ "$policy_rc" -ne 0 ]' in dockerfile
    assert "head -c 4000 /opt/ecc/agentshield-report" not in dockerfile
    ci = (ROOT / ".gitlab-ci.yml").read_text()
    lint = ci.split("\nlint:\n", 1)[1].split("\nsmoke:", 1)[0]
    assert "allow_failure" not in lint
    assert "ruff check" in lint

def test_cli_verified_report_written_and_no_integrity_logged(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    raw = tmp_path / "raw.json"
    output = tmp_path / "filtered.json"
    raw.write_text(json.dumps(make_report(root, [finding])))
    args = ["--raw", str(raw), "--output", str(output),
            "--root", str(root), "--reference", str(reference), "--scan-rc", "2"]
    original = raw.read_bytes()
    assert policy.main(args) == 0
    result = json.loads(output.read_text())
    assert result["summary"]["critical"] == 0
    assert result["pipelinePolicy"]["suppressedCount"] == 1
    assert raw.read_bytes() == original


def test_cli_unproven_secret_still_returns_critical(tmp_path):
    root, reference, finding = setup_files(tmp_path)
    finding["line"] = 1
    raw = tmp_path / "raw.json"
    output = tmp_path / "filtered.json"
    raw.write_text(json.dumps(make_report(root, [finding])))
    args = ["--raw", str(raw), "--output", str(output),
            "--root", str(root), "--reference", str(reference), "--scan-rc", "2"]
    assert policy.main(args) == 2
    assert json.loads(output.read_text())["summary"]["critical"] == 1


def test_cli_malformed_report_returns_error(tmp_path):
    root, reference, _ = setup_files(tmp_path)
    raw = tmp_path / "raw.json"
    output = tmp_path / "filtered.json"
    raw.write_text('{"findings":')
    args = ["--raw", str(raw), "--output", str(output),
            "--root", str(root), "--reference", str(reference), "--scan-rc", "2"]
    assert policy.main(args) == 1
    assert not output.exists()
