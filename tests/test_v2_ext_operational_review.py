"""C12B read-only recovered review adapters on existing host state."""

import hashlib
import json
import shutil
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import v2_ext_operational_maintenance as m
from tests.test_v2_ext_operational_maintenance import host, policy
from tests.test_v2_ext_operational_runner import P, configs, root
from tests.test_v2_ext_recovered_lots import row

META = {
    "provider": "github",
    "expected_commit": "a" * 40,
    "observed_commit": "a" * 40,
    "job": "lint",
    "step": "ruff",
}
SOURCE = b"import sys\nimport os\n\nprint(sys.version, os.name)\n"


def private(p, data):
    p.write_bytes(data)
    p.chmod(0o600)
    return p


def review(h, ops, flags, **kw):
    return m.Maintenance(
        h,
        m.Config(enabled=True, project_sha256=P, operations=ops, **kw),
        policy({"recovered": {"enabled": True, **flags}}),
    )


def correction(h):
    executable = shutil.which("ruff")
    assert executable is not None
    tool = Path(executable).resolve()
    return review(
        h,
        ("ci_diagnosis", "correction_preview"),
        {"ci": True, "autocorrect": True},
        correction_paths=("src/a.py",),
        ruff_executable=str(tool),
        ruff_sha256=hashlib.sha256(tool.read_bytes()).hexdigest(),
    )


def test_default_off_and_extra_policy(tmp_path):
    h = host(tmp_path)
    with pytest.raises(PermissionError):
        m.Maintenance(h, m.Config(), policy({}))
    with pytest.raises(ValueError):
        review(h, ("ci_diagnosis",), {"ci": True, "catalog": True})
    with pytest.raises(ValueError):
        m.Config(
            enabled=True,
            project_sha256=P,
            operations=("correction_preview",),
            correction_paths=("src/a.py",),
            ruff_executable="/tool",
            ruff_sha256=P,
        )
    with pytest.raises(ValueError):
        m.Config(enabled=True, project_sha256=P, correction_paths=("src/a.py",))


def test_diagnosis_is_explicit_bounded_and_redacted(tmp_path):
    h = host(tmp_path)
    r = review(h, ("ci_diagnosis",), {"ci": True, "log_max_bytes": 64})
    log = private(tmp_path / "log", b"I001 fixture-secret")
    before = h.lifecycle.path.read_bytes()
    with pytest.raises(PermissionError):
        r.ci_diagnosis(META, log, authorized=False)
    result = r.ci_diagnosis(META, log, authorized=True)
    assert result["signals"] == ["ruff_i001"]
    assert result["source_authenticated"] is False
    assert "fixture-secret" not in json.dumps(result)
    with pytest.raises(ValueError):
        r.ci_diagnosis(META | {"observed_commit": "b" * 40}, log, authorized=True)
    with pytest.raises(PermissionError):
        r.catalog_preview(tmp_path, {}, authorized=True)
    log.write_bytes(b"x" * 65)
    with pytest.raises(ValueError):
        r.ci_diagnosis(META, log, authorized=True)
    assert h.lifecycle.path.read_bytes() == before


def test_real_ruff_preview_only_and_pin(tmp_path):
    h = host(tmp_path)
    r = correction(h)
    source = private(tmp_path / "a.py", SOURCE)
    log = private(tmp_path / "log", b"I001")
    before = h.lifecycle.path.read_bytes()
    with pytest.raises(PermissionError):
        r.correction_preview(META, log, "src/a.py", source, authorized=False)
    result = r.correction_preview(META, log, "src/a.py", source, authorized=True)
    assert result["status"] == "preview" and "import os" in result["patch"]
    assert result["apply_authorized"] is False
    assert result["production_ready"] is False
    assert source.read_bytes() == SOURCE
    assert h.lifecycle.path.read_bytes() == before
    with patch("scripts.v2_ext_recovered_lots.bounded") as tool:
        with pytest.raises(PermissionError):
            r.correction_preview(META, log, "src/b.py", source, authorized=True)
        other = m.Maintenance(h, replace(r.cfg, ruff_sha256="0" * 64), r.c2)
        with pytest.raises(ValueError, match="digest mismatch"):
            other.correction_preview(META, log, "src/a.py", source, authorized=True)
        tool.assert_not_called()


def test_catalog_never_installs(tmp_path):
    h = host(tmp_path)
    r = review(h, ("catalog_preview",), {"catalog": True})
    folder = tmp_path / "catalog"
    folder.mkdir()
    (folder / "skill.md").write_text("s")
    data = {
        "project_files": ["pyproject.toml"],
        "task": "test",
        "catalog": [row(folder)],
        "version": "2.3.0",
    }
    with pytest.raises(PermissionError):
        r.catalog_preview(folder, data, authorized=False)
    result = r.catalog_preview(folder, data, authorized=True)
    assert result["eligible"][0]["id"] == "skill-python"
    assert result["installation_authorized"] is False
    (folder / "skill.md").write_text("changed")
    assert not r.catalog_preview(folder, data, authorized=True)["eligible"]
    with pytest.raises(ValueError):
        r.catalog_preview(h.lifecycle.root, data, authorized=True)


def test_pending_review_and_private_input(tmp_path):
    h = host(tmp_path)
    r = review(h, ("ci_diagnosis",), {"ci": True})
    log = private(tmp_path / "log", b"I001")
    alias = tmp_path / "alias"
    alias.symlink_to(log)
    with pytest.raises(ValueError):
        r.ci_diagnosis(META, alias, authorized=True)
    log.chmod(0o644)
    with pytest.raises(ValueError):
        r.ci_diagnosis(META, log, authorized=True)
    log.chmod(0o600)
    with h.lifecycle.lock():
        with pytest.raises(BlockingIOError):
            r.ci_diagnosis(META, log, authorized=True)


def test_cli_diagnosis(tmp_path, capsys):
    from scripts import v2_ext_operational_runner as runner

    p = root(tmp_path)
    cfg, central, orchestrator, journal = configs()
    runner.Runner(p, cfg, central, orchestrator, journal, create=True, started=1)
    args = ["--root", str(p)]
    values = {
        "config": asdict(cfg),
        "central": json.loads(central.canonical),
        "orchestrator": asdict(orchestrator),
        "journal": asdict(journal),
        "maintenance": {
            "enabled": True,
            "project_sha256": P,
            "operations": ["ci_diagnosis"],
        },
        "maintenance-central": json.loads(
            policy({"recovered": {"enabled": True, "ci": True}}).canonical
        ),
    }
    for name, value in values.items():
        file = private(tmp_path / (name + ".json"), json.dumps(value).encode())
        args += ["--" + name, str(file)]
    doc = private(tmp_path / "meta.json", json.dumps(META).encode())
    log = private(tmp_path / "log", b"I001")
    command = args + ["ci-diagnosis", "--document", str(doc), "--log", str(log)]
    assert m.main(command) == 2
    capsys.readouterr()
    assert m.main(command + ["--authorize"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["result"]["status"] == "diagnosed"
    assert result["inference_authorized"] is False


def test_selection_preview_single_model_no_launch(tmp_path):
    h = host(tmp_path)
    now = 1_800_000_000
    cfg = m.Config(enabled=True, project_sha256=P, operations=("selection_preview",))
    r = m.Maintenance(
        h,
        cfg,
        policy(
            {
                "recovered": {"enabled": True, "selection": True},
                "selection": {
                    "enabled": True,
                    "min_evaluated": 1,
                    "min_successes_for_latency": 1,
                },
            }
        ),
    )
    req = {
        "purpose": "public-edit",
        "campaign_id": P,
        "account_sha256": P,
        "scope_sha256": P,
        "calls": 1,
        "confirm_free_only": True,
        "authorize_external_processing": True,
    }
    quote = {
        "model": h.model,
        "account_sha256": P,
        "observed_at": now - 1,
        "expires_at": now + 1,
        "evidence_sha256": P,
        "tiers": [
            {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "request": 0}
        ],
    }
    doc = {
        "task": "developer",
        "request": req,
        "quotes": [quote],
        "now": now,
        "performance": {
            "schema": "v3-performance-events/1",
            "events": [
                {
                    "event_sha256": P,
                    "evidence_sha256": P,
                    "model": h.model,
                    "source": "local_observed",
                    "observed_at": now,
                    "outcome": "success",
                    "duration_ms": 100,
                    "cost_usd_micros": 0,
                }
            ],
        },
        "quotas": {h.model: {"as_of": now, "remaining_requests": 5}},
    }
    with pytest.raises(PermissionError):
        r.selection_preview(doc, authorized=False)
    with pytest.raises(PermissionError):
        r.selection_preview(doc | {"request": {}}, authorized=True)
    result = r.selection_preview(doc, authorized=True)
    assert result["launch_authorized"] is False and result["confirmed_free"] is False
    assert result["production_ready"] is False
    with pytest.raises(PermissionError):
        r.selection_preview(
            doc | {"request": req | {"purpose": "private-issue"}}, authorized=True
        )
    with pytest.raises(ValueError):
        r.selection_preview(
            doc | {"quotes": [quote | {"tiers": [quote["tiers"][0] | {"input": 1}]}]},
            authorized=True,
        )


def test_cli_correction_and_catalog(tmp_path, capsys):
    from scripts import v2_ext_operational_runner as runner

    p = root(tmp_path)
    cfg, central, orchestrator, journal = configs()
    h = runner.Runner(p, cfg, central, orchestrator, journal, create=True, started=1)
    r = correction(h)
    mcfg = replace(r.cfg, operations=r.cfg.operations + ("catalog_preview",))
    c2 = policy(
        {
            "recovered": {
                "enabled": True,
                "ci": True,
                "autocorrect": True,
                "catalog": True,
            }
        }
    )
    values = {
        "config": asdict(cfg),
        "central": json.loads(central.canonical),
        "orchestrator": asdict(orchestrator),
        "journal": asdict(journal),
        "maintenance": asdict(mcfg),
        "maintenance-central": json.loads(c2.canonical),
    }
    args = ["--root", str(p)]
    for k, v in values.items():
        file = private(tmp_path / (k + ".json"), json.dumps(v).encode())
        args.extend(["--" + k, str(file)])
    doc = private(tmp_path / "meta.json", json.dumps(META).encode())
    log = private(tmp_path / "log", b"I001")
    src = private(tmp_path / "a.py", SOURCE)
    assert (
        m.main(
            args
            + [
                "correction-preview",
                "--document",
                str(doc),
                "--log",
                str(log),
                "--path",
                "src/a.py",
                "--source",
                str(src),
                "--authorize",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert (
        result["result"]["status"] == "preview"
        and result["inference_authorized"] is False
    )
    folder = tmp_path / "catalog"
    folder.mkdir()
    (folder / "skill.md").write_text("s")
    data = private(
        tmp_path / "catalog.json",
        json.dumps(
            {
                "project_files": ["pyproject.toml"],
                "task": "test",
                "catalog": [row(folder)],
                "version": "2.3.0",
            }
        ).encode(),
    )
    assert (
        m.main(
            args
            + [
                "catalog-preview",
                "--document",
                str(data),
                "--source",
                str(folder),
                "--authorize",
            ]
        )
        == 0
    )
    assert (
        json.loads(capsys.readouterr().out)["result"]["installation_authorized"]
        is False
    )
