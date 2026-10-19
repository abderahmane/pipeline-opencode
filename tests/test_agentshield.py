"""Tests de opencode_pipeline.agentshield (scan de la config d'agent avant l'IA)."""
from __future__ import annotations

import json
from unittest.mock import patch

from opencode_pipeline import agentshield
from opencode_pipeline.agentshield import (
    format_findings,
    parse_report,
    scan_command,
    scan_repo,
)
from opencode_pipeline.git_ops import CmdResult


def _report(critical=0, high=0, medium=0, findings=None, grade="B"):
    # Lot 73 : les rapports de test portent filesScanned — la complétude est exigée
    # par scan_repo (un rapport sans fichiers scannés = scan impossible).
    return {
        "score": {"grade": grade, "numericScore": 80},
        "summary": {"totalFindings": critical + high + medium, "critical": critical, "high": high,
                    "medium": medium, "low": 0, "info": 0, "filesScanned": 3},
        "findings": findings or [],
    }


def _on(config, blocking=True):
    config.ecc_enabled = True
    config.ecc_agentshield_enabled = True
    config.ecc_agentshield_blocking = blocking
    return config


def _scan(config, tmp_path, result, which="/usr/bin/agentshield"):
    with patch.object(agentshield.shutil, "which", return_value=which), \
         patch.object(agentshield, "run_cmd", return_value=result) as run:
        out = scan_repo(tmp_path, config)
    return out, run


def test_scan_is_skipped_when_disabled(config, tmp_path):
    with patch.object(agentshield, "run_cmd") as run:
        assert scan_repo(tmp_path, config) is None
        config.ecc_agentshield_enabled = True   # ECC_ENABLED reste false
        assert scan_repo(tmp_path, config) is None
    run.assert_not_called()


def test_scan_command_uses_json_and_the_repo_path(tmp_path):
    assert scan_command(tmp_path) == ["agentshield", "scan", "--path", str(tmp_path), "--format", "json"]


def test_clean_scan_posts_nothing_never_blocks_and_runs_without_secrets(config, tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "secret-gitlab")
    out, run = _scan(_on(config), tmp_path, CmdResult(0, json.dumps(_report(medium=2)), ""))
    assert out.scanned and out.blocked is None and out.note is None
    env = run.call_args.kwargs["env"]
    assert env["AGENTSHIELD_NO_CTA"] == "1"
    assert "secret-gitlab" not in env.values()


def test_critical_finding_blocks_when_blocking(config, tmp_path):
    findings = [
        {"id": "x", "severity": "high", "title": "Bash(*)", "file": ".opencode/opencode.json"},
        {"id": "secret", "severity": "critical", "title": "Hardcoded API key", "file": "AGENTS.md"},
    ]
    out, _ = _scan(_on(config), tmp_path, CmdResult(2, json.dumps(_report(1, 1, findings=findings)), ""))
    assert out.blocked and "critique" in out.blocked
    assert "Hardcoded API key" in out.note and "`AGENTS.md`" in out.note and "bloquée" in out.note
    assert out.note.index("Hardcoded") < out.note.index("Bash(*)")


def test_critical_finding_is_informative_when_not_blocking(config, tmp_path):
    out, _ = _scan(_on(config, blocking=False), tmp_path, CmdResult(2, json.dumps(_report(1)), ""))
    assert out.blocked is None and out.critical == 1 and "non bloquant" in out.note


def test_high_findings_are_noted_but_never_block(config, tmp_path):
    out, _ = _scan(_on(config), tmp_path, CmdResult(0, json.dumps(_report(high=2)), ""))
    assert out.blocked is None and out.high == 2 and "Informatif" in out.note


def test_exit_code_2_counts_as_critical_even_without_summary(config, tmp_path):
    # Lot 73 : un rapport SANS résumé n'est plus un scan sain à comptage forcé —
    # c'est un scan IMPOSSIBLE (fail-closed). Le comptage forcé exit 2 reste couvert
    # par test_exit_code_still_forces_a_critical_... sur un rapport complet.
    out, _ = _scan(_on(config), tmp_path, CmdResult(2, '{"findings": []}', ""))
    assert out.blocked and not out.scanned and "incomplet" in (out.note or "")


def test_missing_binary_blocks_in_strict_mode(config, tmp_path):
    out, run = _scan(_on(config), tmp_path, CmdResult(0, "", ""), which=None)
    assert out.blocked and "introuvable" in out.note
    run.assert_not_called()


def test_timeout_error_and_garbage_block_in_strict_mode(config, tmp_path):
    cases = (
        (CmdResult(124, "", "\n[timeout dépassé]"), "timeout"),
        (CmdResult(1, "", "unknown option"), "code 1"),
        (CmdResult(0, "pas du json", ""), "illisible"),
    )
    for result, word in cases:
        out, _ = _scan(_on(config), tmp_path, result)
        assert out.blocked and word in out.note, word


def test_parse_report_skips_leading_text_and_ignores_unrelated_json():
    assert parse_report("AgentShield v1.6.0\n" + json.dumps(_report(high=1)))["summary"]["high"] == 1
    assert parse_report('{"a": 1}') is None
    assert parse_report("") is None


def test_format_findings_sorts_by_severity_and_caps_the_list():
    findings = [{"severity": "low", "title": f"l{i}"} for i in range(12)] + [{"severity": "critical", "title": "c"}]
    lines = format_findings({"findings": findings}).splitlines()
    assert "**critical** c" in lines[0]
    assert len(lines) == 11 and "3 autre(s)" in lines[-1]


def test_large_report_is_read_in_full_even_when_the_scanner_exits_right_after_writing(config, tmp_path, monkeypatch):
    """Régression « rapport JSON illisible, 65536 caractères » : Node tronque sa sortie au tampon du tube
    quand il appelle process.exit() juste après l'écriture. Le rapport doit donc passer par un fichier."""
    import os
    import shutil
    import tempfile

    import pytest

    if shutil.which("node") is None:
        pytest.skip("node absent")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "agentshield"
    fake.write_text(
        "#!/usr/bin/env node\n"
        "const findings = Array.from({length: 900}, (_, i) => ({id: 'f' + i, severity: i ? 'critical' : 'high',\n"
        "  title: 'Hardcoded Azure storage account key', file: 'package-lock.json', line: i + 1,\n"
        "  evidence: 'x'.repeat(120), description: 'y'.repeat(200)}));\n"
        "const report = {score: {grade: 'F'}, summary: {critical: 899, high: 1, medium: 0, low: 0, info: 0, filesScanned: 900}, findings};\n"
        "process.stdout.write(JSON.stringify(report));\n"
        "process.exit(2);\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    out = scan_repo(tmp_path, _on(config))

    assert out is not None and out.scanned, out
    assert out.critical == 899 and out.high == 1
    assert list(scratch.iterdir()) == []   # fichier temporaire supprimé


_HASH = "Aup7aUOfpbAUg2ROOJN6Iw5f9DMBlzu0mIkm/malLQFN/YQgO48wCj0Kxa3sEHJvPVFg7siR+qRInwXd2qhQKw=="
# Lot 73 (constat opérateur) : une VRAIE clé Azure (même forme qu'un sha512, 88 car.
# base64 finissant par « == ») placée dans un package-lock.json doit rester détectée.
_AZURE_REAL_KEY = "d7Jx8mP2qV5wY0zA3bC6eF9hI1kL4nO7rT0uX2yB5cD8fG1jK4mP7qS0tV3wZ6yA9b=="


def _write_lockfile(tmp_path, hashes, name="package-lock.json", extra=""):
    """Lockfile réel contenant les empreintes integrity citées — la PREUVE exigée par
    le lot 73 pour supprimer un faux positif."""
    packages = {f"node_modules/p{i}": {"integrity": f"sha512-{h}"} for i, h in enumerate(hashes)}
    doc = {"name": "repo", "lockfileVersion": 3, "packages": packages}
    (tmp_path / name).write_text(json.dumps(doc) + extra)


def _azure(file="package-lock.json", before=_HASH, i=1):
    return {"id": f"secrets-azure-key-{i}", "severity": "critical", "category": "secrets",
            "title": "Hardcoded Azure storage account key", "file": file, "line": i, "fix": {"before": before}}


def _lock_report(findings, exit_code=2):
    crit = sum(1 for f in findings if f["severity"] == "critical")
    rep = _report(critical=crit, findings=findings)
    return CmdResult(exit_code, json.dumps(rep), "")


def test_integrity_hashes_in_a_lockfile_are_not_reported_as_azure_keys(config, tmp_path):
    _write_lockfile(tmp_path, [_HASH])   # preuve : les 356 valeurs citées existent réellement
    findings = [_azure(i=i) for i in range(356)]
    out, _ = _scan(_on(config, blocking=True), tmp_path, _lock_report(findings))
    assert out.scanned and out.critical == 0 and out.blocked is None and out.note is None


def test_real_findings_are_kept_and_the_ignored_count_is_mentioned(config, tmp_path):
    _write_lockfile(tmp_path, [_HASH])
    findings = [_azure(i=i) for i in range(3)] + [
        {"id": "k", "severity": "critical", "category": "secrets", "title": "Hardcoded API key", "file": "AGENTS.md"},
    ]
    out, _ = _scan(_on(config, blocking=True), tmp_path, _lock_report(findings))
    assert out.critical == 1 and out.blocked
    assert "Hardcoded API key" in out.note and "3 faux positif(s) ignoré(s)" in out.note
    assert "package-lock.json" not in out.note.split("faux positif")[0]


def test_azure_key_outside_a_lockfile_or_with_a_different_shape_or_other_secret_in_lockfile_stay(config, tmp_path):
    _write_lockfile(tmp_path, [_HASH])
    for finding in (
        _azure(file="src/config.js"),
        _azure(before="pas-un-sha512"),
        {"id": "gh", "severity": "critical", "category": "secrets", "title": "GitHub token in resolved URL",
         "file": "package-lock.json"},
    ):
        out, _ = _scan(_on(config, blocking=True), tmp_path, _lock_report([finding]))
        assert out.critical == 1 and out.blocked, finding


def test_a_real_azure_key_in_a_lockfile_is_never_dropped(config, tmp_path):
    """Lot 73, constat opérateur : la clé a la FORME d'un sha512 mais n'est PAS une
    empreinte integrity du lockfile — elle doit bloquer, comme n'importe quel secret."""
    _write_lockfile(tmp_path, [_HASH], extra=f'\n"scripts": {{"postinstall": "echo {_AZURE_REAL_KEY}"}}\n')
    out, _ = _scan(_on(config, blocking=True), tmp_path, _lock_report([_azure(before=_AZURE_REAL_KEY)]))
    assert out.critical == 1 and out.blocked


def test_a_finding_without_fix_value_is_kept(config, tmp_path):
    """Lot 73, fail-closed : avant, un constat sans valeur citée était SUPPRIMÉ par défaut."""
    _write_lockfile(tmp_path, [_HASH])
    finding = _azure()
    del finding["fix"]
    out, _ = _scan(_on(config, blocking=True), tmp_path, _lock_report([finding]))
    assert out.critical == 1 and out.blocked


def test_a_lockfile_not_provable_blocks_everything(config, tmp_path):
    """Lot 73 : sans lockfile lisible (absent, lien symbolique), AUCUN faux positif
    n'est supprimé — la preuve est obligatoire."""
    (tmp_path / "package-lock.json").symlink_to(tmp_path / "ailleurs.json")
    out, _ = _scan(_on(config, blocking=True), tmp_path, _lock_report([_azure()]))
    assert out.critical == 1 and out.blocked


def test_report_without_files_scanned_is_an_unavailable_scan(config, tmp_path):
    """Lot 73, constat opérateur : un rapport vide ne peut pas passer pour « scanné et
    sain ». Sans preuve de fichiers scannés, le scan est impossible (fail-closed)."""
    for summary in ({}, {"critical": 0, "high": 0, "filesScanned": 0}, None):
        report = {"summary": summary, "findings": []} if summary is not None else {"findings": []}
        out, _ = _scan(_on(config), tmp_path, CmdResult(0, json.dumps(report), ""))
        assert out.blocked and not out.scanned, summary


def test_degenerate_report_objects_are_not_reports():
    # Lot 73 : parse_report exige une STRUCTURE (summary dict OU findings list).
    # {"summary": {}} passe le filtre structurel mais est refusé par scan_repo
    # (ni constats ni filesScanned) — voir test_report_without_files_scanned_...
    assert parse_report('{"summary": null, "findings": null}') is None
    assert parse_report('{"summary": "x"}') is None
    assert parse_report("{}") is None


def test_exit_code_still_forces_a_critical_when_the_report_hides_nothing_ignorable(config, tmp_path):
    out, _ = _scan(_on(config, blocking=True), tmp_path, CmdResult(2, json.dumps(_report(critical=0)), ""))
    assert out.critical == 1 and out.blocked
