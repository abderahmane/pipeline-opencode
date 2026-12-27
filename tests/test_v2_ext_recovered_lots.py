from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from scripts import (
    v2_ext_independent_audit as audit,
)
from scripts import (
    v2_ext_recovered_lots as r,
)
from scripts import (
    v2_ext_selection as selection,
)

COMMIT = "a" * 40
PIN = "b" * 64


def test_default_and_unknown_options():
    p = r.Config.from_mapping({})
    assert not p.enabled and not p.autocorrect and not p.ci and not p.catalog
    assert p.audit_count == 1 and p.git_workers == 2 and not p.allow_multiple_audits
    for raw in (
        {"x": True},
        {"enabled": 1},
        {"ci": True},
        {"enabled": True, "git_workers": 5},
        {"enabled": True, "audit_count": 2},
    ):
        with pytest.raises(ValueError):
            r.Config.from_mapping(raw)


def test_all_disabled_without_io(tmp_path):
    p = r.Config()
    assert (
        r.diagnose(
            p,
            provider="bad",
            expected_commit="",
            observed_commit="",
            job="",
            step="",
            log=b"",
        )["status"]
        == "disabled"
    )
    assert (
        r.catalog_preview(p, tmp_path / "missing", (), "bogus", [], "bad")["status"]
        == "disabled"
    )
    assert (
        r.correction_preview(p, "bad", b"", {}, (), Path("/missing"))["status"]
        == "disabled"
    )
    assert (
        r.selection_preview(
            p,
            selection.Config(),
            task="bad",
            request={},
            quotes=[],
            active_model="",
            document={},
            quotas={},
            now=0,
        )["status"]
        == "disabled"
    )
    with pytest.raises(PermissionError):
        r.AuditBatch(p, [], candidate_sha256=PIN, evidence={}, now=1)
    assert (
        r.prepare_batch(
            p, tmp_path / "missing", tmp_path / "missing", COMMIT, "bad", []
        )["status"]
        == "disabled"
    )
    with pytest.raises(PermissionError):
        r.ErrorMemory(tmp_path / "missing", p, create=True)


def test_ci_digest_only_and_commit():
    p = r.Config(enabled=True, ci=True)
    report = r.diagnose(
        p,
        provider="github",
        expected_commit=COMMIT,
        observed_commit=COMMIT,
        job="lint",
        step="ruff",
        log=b"src/a.py:1: I001 bad\nHTTP 429\nSECRET_TOKEN=xyz",
    )
    assert report["signals"] == ["http_429", "ruff_i001"]
    assert report["cause_proven"] is False and "xyz" not in json.dumps(report)
    with pytest.raises(ValueError):
        r.diagnose(
            p,
            provider="gitlab",
            expected_commit=COMMIT,
            observed_commit="c" * 40,
            job="j",
            step="s",
            log=b"mypy",
        )
    assert r.diagnose(
        p,
        provider="gitlab",
        expected_commit=COMMIT,
        observed_commit=COMMIT,
        job="j",
        step="s",
        log=b"unknown",
    )["signals"] == ["unknown"]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"mypy: error:", "mypy"),
        (b"pytest FAILED", "pytest"),
        (b"compile error", "compilation"),
        (b"timed out", "timeout"),
        (b"macOS Linux incompatible", "platform"),
        (b"V1 integrity violation", "integrity"),
        (b"HTTP 502", "http_5xx"),
    ],
)
def test_ci_categories(payload, expected):
    p = r.Config(enabled=True, ci=True)
    assert (
        expected
        in r.diagnose(
            p,
            provider="gitlab",
            expected_commit=COMMIT,
            observed_commit=COMMIT,
            job="build",
            step="test",
            log=payload,
        )["signals"]
    )


def test_i001_preview_actual_ruff(tmp_path):
    import shutil

    p = r.Config(enabled=True, ci=True, autocorrect=True)
    report = r.diagnose(
        p,
        provider="github",
        expected_commit=COMMIT,
        observed_commit=COMMIT,
        job="lint",
        step="ruff",
        log=b"I001",
    )
    src = b"import sys\nimport os\n\nprint(sys.version, os.name)\n"
    tool = shutil.which("ruff")
    assert tool is not None
    output = r.correction_preview(
        p, "src/a.py", src, report, ("src/a.py",), Path(tool).resolve()
    )
    assert (
        output["status"] == "preview"
        and output["requires_review"]
        and "import os" in output["patch"]
    )
    assert output["production_ready"] is False
    for path in ("tests/test_a.py", "scripts/v2_x.py", "../a.py", "other.py"):
        with pytest.raises(ValueError):
            r.correction_preview(
                p,
                path,
                src,
                report,
                ("src/a.py",) if path == "other.py" else ("src/a.py", path),
                Path(tool).resolve(),
            )


def test_no_ruff_on_non_i001():
    p = r.Config(enabled=True, ci=True, autocorrect=True)
    report = r.diagnose(
        p,
        provider="gitlab",
        expected_commit=COMMIT,
        observed_commit=COMMIT,
        job="j",
        step="s",
        log=b"pytest FAILED",
    )
    assert (
        r.correction_preview(
            p, "src/a.py", b"print(1)", report, ("src/a.py",), Path("/missing")
        )["status"]
        == "manual_review"
    )


def row(root, *, sha=None, permissions=None):
    return {
        "id": "skill-python",
        "kind": "skill",
        "file": "skill.md",
        "sha256": sha or hashlib.sha256((root / "skill.md").read_bytes()).hexdigest(),
        "technologies": ["python"],
        "tasks": ["test"],
        "permissions": permissions or ["read"],
        "min_version": "1.0.0",
        "max_version": "3.0.0",
    }


def test_catalog_filters_and_hash(tmp_path):
    root = tmp_path / "catalog"
    root.mkdir()
    (root / "skill.md").write_text("s")
    p = r.Config(enabled=True, catalog=True)
    args = (p, root, ("pyproject.toml",), "test")
    result = r.catalog_preview(*args, [row(root)], "2.3.0")
    assert (
        result["technologies"] == ["python"]
        and result["eligible"][0]["id"] == "skill-python"
    )
    assert result["installation_authorized"] is False
    assert not r.catalog_preview(*args, [row(root, sha=PIN)], "2.3.0")["eligible"]
    assert not r.catalog_preview(*args, [row(root, permissions=["shell"])], "2.3.0")[
        "eligible"
    ]
    assert not r.catalog_preview(*args, [row(root)], "4.0.0")["eligible"]
    (root / "skill.md").unlink()
    (root / "skill.md").symlink_to("/etc/passwd")
    assert not r.catalog_preview(*args, [row(root, sha=PIN)], "2.3.0")["eligible"]


def reviewer(label):
    key = Ed25519PrivateKey.generate()
    cfg = audit.Config(
        enabled=True,
        reviewer_id=label,
        model="groq/openai/gpt-oss-120b",
        public_key_hex=key.public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
        .hex(),
        scopes=("security",),
    )
    return cfg, key


def sign(key, req, passed=True):
    report = {
        "schema": "v3-audit-report/1",
        "request_sha256": audit.digest(req),
        "reviewer_id": req["reviewer_id"],
        "model": req["model"],
        "completed_at": 2,
        "checks": {"security": "pass" if passed else "fail"},
        "findings": [],
    }
    return report, key.sign(audit.canonical(report)).hex()


def test_single_review_and_signed_gate():
    p = r.Config(enabled=True, audit=True)
    cfg, key = reviewer("reviewer-a")
    batch = r.AuditBatch(
        p, [cfg], candidate_sha256=PIN, evidence={"patch": "c" * 64}, now=1
    )
    assert len(batch.requests) == 1 and batch.status()["status"] == "pending"
    report, sig = sign(key, batch.requests[0])
    batch.accept("reviewer-a", report, sig, now=2)
    assert batch.status()["status"] == "signed_reviews_pass"
    assert batch.status()["production_ready"] is False
    with pytest.raises(ValueError):
        batch.accept("reviewer-a", report, sig, now=2)


def test_extra_reviews_need_budget_and_distinct_keys():
    p = r.Config(enabled=True, audit=True, audit_count=2, allow_multiple_audits=True)
    a, ka = reviewer("a")
    b, kb = reviewer("b")
    kwargs = {"candidate_sha256": PIN, "evidence": {"patch": "c" * 64}, "now": 1}
    with pytest.raises(PermissionError):
        r.AuditBatch(p, [a, b], **kwargs)
    with pytest.raises(ValueError):
        r.AuditBatch(p, [a, a], approved_extra=True, extra_budget=1, **kwargs)
    batch = r.AuditBatch(p, [a, b], approved_extra=True, extra_budget=1, **kwargs)
    assert batch.status()["status"] == "pending"
    for req, key, passed in zip(batch.requests, [ka, kb], [True, False], strict=True):
        report, sig = sign(key, req, passed)
        batch.accept(req["reviewer_id"], report, sig, now=2)
    assert batch.status()["status"] == "blocked"


def test_memory_persists_idempotent_and_isolated(tmp_path):
    p = r.Config(enabled=True, memory=True, max_memory_records=2)
    root = tmp_path / "memory"
    root.mkdir(mode=0o700)
    m = r.ErrorMemory(root, p, create=True)
    evidence = "c" * 64
    args = dict(
        project_sha256=PIN,
        event_sha256="d" * 64,
        commit=COMMIT,
        category="ruff_i001",
        correction_sha256="e" * 64,
        evidence_sha256=evidence,
        authorized=True,
    )
    assert m.record(**args) == "recorded"
    assert m.record(**args) == "already_recorded"
    with pytest.raises(ValueError):
        m.record(**{**args, "category": "pytest"})
    assert r.ErrorMemory(root, p).recall(PIN, "ruff_i001")["occurrences"] == 1
    assert m.recall("f" * 64, "ruff_i001")["occurrences"] == 0
    with pytest.raises(PermissionError):
        m.record(**{**args, "authorized": False})
    with pytest.raises(ValueError):
        m.record(**{**args, "event_sha256": "a" * 64, "evidence_sha256": None})
    assert b"SECRET_TOKEN" not in (root / "errors.sqlite3").read_bytes()


def test_parallel_git_independent_and_duplicate_guard(tmp_path):
    from opencode_pipeline.v2_real_git import git

    p = r.Config(enabled=True, parallel=True)
    source = tmp_path / "src"
    source.mkdir()
    git(source, "init")
    (source / "a.py").write_text("a=1\n")
    (source / "b.py").write_text("b=2\n")
    git(source, "add", "a.py", "b.py")
    git(source, "commit", "-m", "base")
    commit = git(source, "rev-parse", "HEAD").decode().strip()
    out = tmp_path / "out"
    out.mkdir(mode=0o700)
    tasks = [r.Issue("1", ("a.py",)), r.Issue("2", ("b.py",))]
    result = r.prepare_batch(p, source, out, commit, "batch", tasks)
    assert result["status"] == "prepared" and not result["launch_authorized"]
    one = out / "batch" / "1"
    two = out / "batch" / "2"
    (one / "a.py").write_text("changed")
    assert (two / "a.py").read_text() == "a=1\n" and (
        source / "a.py"
    ).read_text() == "a=1\n"
    with pytest.raises(FileExistsError):
        r.prepare_batch(p, source, out, commit, "batch", tasks)
    with pytest.raises(ValueError):
        r.prepare_batch(
            p,
            source,
            out,
            commit,
            "conflict",
            [r.Issue("3", ("a.py",)), r.Issue("4", ("a.py",))],
        )
    assert not (out / "conflict").exists()


def test_selection_block_paid_or_missing_route():
    p = r.Config(enabled=True, selection=True)
    cfg = selection.Config(enabled=True)
    request = {
        "purpose": "public-edit",
        "campaign_id": PIN,
        "account_sha256": PIN,
        "scope_sha256": PIN,
        "calls": 1,
        "confirm_free_only": True,
        "authorize_external_processing": True,
    }
    with pytest.raises(ValueError):
        r.selection_preview(
            p,
            cfg,
            task="developer",
            request=request,
            quotes=[],
            active_model="opencode/big-pickle",
            document={},
            quotas={},
            now=100,
        )
    quote = {
        "model": "opencode/big-pickle",
        "account_sha256": PIN,
        "observed_at": 99,
        "expires_at": 101,
        "evidence_sha256": PIN,
        "tiers": [
            {"input": 1, "output": 0, "cache_read": 0, "cache_write": 0, "request": 0}
        ],
    }
    with pytest.raises(ValueError):
        r.selection_preview(
            p,
            cfg,
            task="developer",
            request=request,
            quotes=[quote],
            active_model="opencode/big-pickle",
            document={},
            quotas={},
            now=100,
        )


def test_config_json_strict(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"enabled":true,"ci":true}')
    assert r.load_config(path).ci
    for bad in ('{"enabled":true,"enabled":false}', '{"unknown":true}', "[]"):
        path.write_text(bad)
        with pytest.raises(ValueError):
            r.load_config(path)
    assert r.load_config(Path("v2-recovered.example.json")) == r.Config()


@pytest.mark.parametrize(
    "cost,remaining,expected",
    [(0, 5, True), (1, 5, False), (None, 5, False), (0, 0, False)],
)
def test_selection_zero_price_and_measured_cost_gate(cost, remaining, expected):
    now = 1_800_000_000
    model = "opencode/big-pickle"
    cfg = selection.Config(enabled=True, min_evaluated=1, min_successes_for_latency=1)
    request = {
        "purpose": "public-edit",
        "campaign_id": PIN,
        "account_sha256": PIN,
        "scope_sha256": PIN,
        "calls": 1,
        "confirm_free_only": True,
        "authorize_external_processing": True,
    }
    quote = {
        "model": model,
        "account_sha256": PIN,
        "observed_at": now - 1,
        "expires_at": now + 1,
        "evidence_sha256": PIN,
        "tiers": [
            {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "request": 0}
        ],
    }
    doc = {
        "schema": "v3-performance-events/1",
        "events": [
            {
                "event_sha256": PIN,
                "evidence_sha256": PIN,
                "model": model,
                "source": "local_observed",
                "observed_at": now,
                "outcome": "success",
                "duration_ms": 100,
                "cost_usd_micros": cost,
            }
        ],
    }
    result = r.selection_preview(
        r.Config(enabled=True, selection=True),
        cfg,
        task="developer",
        request=request,
        quotes=[quote],
        active_model="groq/openai/gpt-oss-120b",
        document=doc,
        quotas={model: {"as_of": now, "remaining_requests": remaining}},
        now=now,
    )
    assert (result["recommendation"]["recommended_model"] == model) is expected
    assert result["launch_authorized"] is False and result["confirmed_free"] is False
