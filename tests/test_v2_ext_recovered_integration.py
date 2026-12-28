"""Local C2/C3/C4 contracts; no remote transport or paid calls."""

import hashlib
import json
import shutil
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opencode_pipeline.v2_real_git import git
from scripts import v2_ext_central_config as c
from scripts import v2_ext_independent_audit as audit
from scripts import v2_ext_orchestrator as o
from scripts import v2_ext_recovered_lots as r
from scripts import v2_ext_transaction_journal as j

PIN = "a" * 64
COMMIT = "b" * 40
MODEL = "opencode/big-pickle"
NOW = 1_800_000_000


def build(settings, *, ops=("recovered",), extra=None, **kwargs):
    config = c.parse(
        json.dumps(
            {
                "enabled": True,
                "active_model": MODEL,
                "modules": {"recovered": settings, **(extra or {})},
            }
        ).encode()
    )
    return o.Orchestrator(config, o.Config(enabled=True, operations=ops), **kwargs)


def test_legacy_digest_kept_and_example():
    assert (
        c.parse(b"{}").digest
        == "e8e33ca0b0cee4d27e869153f34a335bfb774cf5c800de814024a548e9d17250"
    )
    assert (
        c.parse(b'{"enabled":true,"modules":{"performance":{"enabled":true}}}').digest
        == "9a28c88b4d7c08bc95310d3a0f61942e82eaffca9ba5a1fe7331cafcc301b2fa"
    )
    assert c.parse(c.example()).canonical == c.parse(b"{}").canonical
    assert c.parse(b"{}").module("recovered") == r.Config()
    assert (
        c.parse(Path("v2-central-config.example.json").read_bytes()).canonical
        == c.parse(b"{}").canonical
    )


@pytest.mark.parametrize(
    "data",
    [
        {"enabled": False, "modules": {"recovered": {"enabled": True}}},
        {
            "enabled": True,
            "modules": {"recovered": {"enabled": True, "autocorrect": True}},
        },
        {"enabled": True, "modules": {"recovered": {"enabled": True, "audit": True}}},
        {
            "enabled": True,
            "modules": {"recovered": {"enabled": True, "selection": True}},
        },
        {
            "enabled": True,
            "modules": {
                "recovered": {"enabled": True, "selection": True},
                "selection": {"enabled": True, "source": "synthetic"},
            },
            "active_model": MODEL,
        },
    ],
)
def test_invalid_central_dependencies(data):
    with pytest.raises(ValueError):
        c.parse(json.dumps(data).encode())


def test_config_roundtrip_and_limits():
    data = {
        "enabled": True,
        "modules": {"recovered": {"enabled": True, "ci": True, "log_max_bytes": 42}},
    }
    v = c.parse(json.dumps(data).encode())
    assert c.parse(v.canonical) == v
    assert v.module("recovered").log_max_bytes == 42
    assert v.digest != c.parse(b'{"enabled":true}').digest


def test_facade_disabled_and_unapproved(tmp_path):
    r0 = o.Orchestrator(c.parse(b"{}"), o.Config())
    with pytest.raises(PermissionError):
        r0.recovered_memory_init(authorized=True)
    f = build({"enabled": True, "ci": True})
    with patch.object(r, "diagnose") as call:
        for flag in (False, 1):
            with pytest.raises(PermissionError):
                f.recovered_diagnose(
                    provider="github",
                    expected_commit=COMMIT,
                    observed_commit=COMMIT,
                    job="lint",
                    step="ruff",
                    log=b"I001",
                    authorized=flag,
                )
        call.assert_not_called()
    with patch.object(r, "catalog_preview") as call:
        with pytest.raises(PermissionError):
            f.recovered_catalog(tmp_path, (), "test", [], "1.0.0", authorized=True)
        call.assert_not_called()
    with pytest.raises(ValueError):
        build({"enabled": True, "memory": True})


def test_diagnosis_to_ruff_via_central():
    f = build({"enabled": True, "ci": True, "autocorrect": True, "log_max_bytes": 32})
    args = dict(
        provider="gitlab",
        expected_commit=COMMIT,
        observed_commit=COMMIT,
        job="lint",
        step="ruff",
        authorized=True,
    )
    with pytest.raises(ValueError):
        f.recovered_diagnose(**args, log=b"x" * 33)
    report = f.recovered_diagnose(**args, log=b"I001")
    tool = shutil.which("ruff")
    assert tool is not None
    result = f.recovered_correction(
        "src/a.py",
        b"import sys\nimport os\n\nprint(sys.version, os.name)\n",
        report,
        ("src/a.py",),
        Path(tool).resolve(),
        authorized=True,
    )
    assert result["status"] == "preview" and not result["apply_authorized"]


def test_catalog_via_facade(tmp_path):
    f = build({"enabled": True, "catalog": True})
    raw = b"local skill"
    (tmp_path / "skill.md").write_bytes(raw)
    row = {
        "id": "p",
        "kind": "skill",
        "file": "skill.md",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "technologies": ["python"],
        "tasks": ["test"],
        "permissions": ["read"],
        "min_version": "1.0.0",
        "max_version": "2.0.0",
    }
    result = f.recovered_catalog(
        tmp_path, ("pyproject.toml",), "test", [row], "1.0.0", authorized=True
    )
    assert result["eligible"][0]["id"] == "p" and not result["installation_authorized"]


def reviewer():
    key = Ed25519PrivateKey.generate()
    cfg = audit.Config(
        enabled=True,
        reviewer_id="primary",
        model="groq/openai/gpt-oss-120b",
        public_key_hex=key.public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
        .hex(),
        scopes=("security",),
    )
    return cfg, key


def test_audit_reuses_pinned_primary_and_prevents_second_channel():
    cfg, key = reviewer()
    extra = {"independent_audit": asdict(cfg)}
    params = {"enabled": True, "audit": True}
    with pytest.raises(ValueError):
        build(params, ops=("recovered", "independent_audit"), extra=extra)
    f = build(params, extra=extra)
    batch = f.recovered_audit_prepare(
        candidate_sha256=PIN, evidence={"patch": PIN}, now=1, authorized=True
    )
    assert batch.requests[0]["reviewer_id"] == "primary"
    report = {
        "schema": "v3-audit-report/1",
        "request_sha256": audit.digest(batch.requests[0]),
        "reviewer_id": cfg.reviewer_id,
        "model": cfg.model,
        "completed_at": 2,
        "checks": {"security": "pass"},
        "findings": [],
    }
    batch.accept(
        cfg.reviewer_id, report, key.sign(audit.canonical(report)).hex(), now=2
    )
    assert batch.status()["status"] == "signed_reviews_pass"
    assert not batch.status()["release_authorized"]


def make_journal(root, facade, create=True):
    return j.TransactionalOrchestrator(
        facade,
        j.Journal(
            root, j.Config(enabled=True, operations=("recovered",)), create=create
        ),
    )


def test_memory_writes_at_most_once_and_restart(tmp_path):
    memory = tmp_path / "memory"
    log = tmp_path / "journal"
    for path in (memory, log):
        path.mkdir(mode=0o700)
    settings = {"enabled": True, "memory": True}
    f = build(settings, recovered_memory_root=memory)
    t = make_journal(log, f)
    kw = dict(request_sha256=PIN, authorized=True)
    t.execute("recovered_memory_init", operation_id="init", **kw)
    args = dict(
        project_sha256=PIN, event_sha256="c" * 64, commit=COMMIT, category="ruff_i001"
    )
    assert (
        t.execute("recovered_memory_record", operation_id="event", **kw, **args)
        == "recorded"
    )
    restarted = build(settings, recovered_memory_root=memory)
    t2 = make_journal(log, restarted, create=False)
    with pytest.raises(j.DuplicateOperation):
        t2.execute("recovered_memory_record", operation_id="event", **kw, **args)
    assert (
        restarted.recovered_memory_recall(PIN, "ruff_i001", authorized=True)[
            "occurrences"
        ]
        == 1
    )
    assert t2.journal.status("event")["state"] == "completed"


def test_journal_refuses_disabled_before_reserving(tmp_path):
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    f = build({"enabled": True, "ci": True})
    t = make_journal(root, f)
    with pytest.raises(PermissionError):
        t.execute(
            "recovered_memory_init",
            operation_id="x",
            request_sha256=PIN,
            authorized=True,
        )
    assert t.journal.status("x") is None


def test_parallel_real_git_journal(tmp_path):
    src, out, log = (tmp_path / x for x in ("src", "out", "journal"))
    for path in (src, out, log):
        path.mkdir(mode=0o700)
    git(src, "init")
    (src / "a.py").write_text("a=1\n")
    git(src, "add", "a.py")
    git(src, "commit", "-m", "base")
    commit = git(src, "rev-parse", "HEAD").decode().strip()
    f = build({"enabled": True, "parallel": True})
    t = make_journal(log, f)
    kwargs = dict(operation_id="batch-1", request_sha256=PIN, authorized=True)
    args = (src, out, commit, "batch", [r.Issue("a", ("a.py",))])
    assert t.execute("recovered_prepare_batch", *args, **kwargs)["status"] == "prepared"
    with pytest.raises(j.DuplicateOperation):
        t.execute("recovered_prepare_batch", *args, **kwargs)
    assert (out / "batch" / "a" / "a.py").read_text() == "a=1\n"


def test_selection_central_model_and_zero_cost():
    settings = {"enabled": True, "selection": True}
    extra = {
        "selection": {
            "enabled": True,
            "min_evaluated": 1,
            "min_successes_for_latency": 1,
        }
    }
    with pytest.raises(ValueError):
        build(settings, extra=extra)
    f = build(settings, ops=("recovered", "selection"), extra=extra)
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
        "model": MODEL,
        "account_sha256": PIN,
        "observed_at": NOW - 1,
        "expires_at": NOW + 1,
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
                "model": MODEL,
                "source": "local_observed",
                "observed_at": NOW,
                "outcome": "success",
                "duration_ms": 100,
                "cost_usd_micros": 0,
            }
        ],
    }
    result = f.recovered_selection(
        task="developer",
        request=request,
        quotes=[quote],
        quotas={MODEL: {"as_of": NOW, "remaining_requests": 5}},
        now=NOW,
        document=doc,
        authorized=True,
    )
    assert result["recommendation"]["recommended_model"] == MODEL
    assert f.status()["active_model"] == MODEL and not result["launch_authorized"]
