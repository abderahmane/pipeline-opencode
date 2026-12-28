import json
from dataclasses import asdict, replace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from scripts import v2_ext_central_config as c
from scripts import v2_ext_independent_audit as audit
from scripts import v2_ext_operational_maintenance as maintenance
from scripts import v2_ext_operational_runner as runner
from scripts import v2_ext_transaction_journal as j
from scripts.v2_ext_recovered_lots import Issue
from tests.test_v2_ext_operational_runner import (
    MODEL,
    P,
    configs,
    git_fixture,
    inspection_configs,
    root,
    start,
)

DOC = {"schema": "v3-performance-events/1", "events": []}
EVIDENCE = {"diff": "b" * 64}
RECORD = {"event_sha256": "c" * 64, "commit": "d" * 40, "category": "unknown"}


def host(tmp_path):
    return runner.Runner(root(tmp_path), *configs(), create=True, started=1)


def policy(modules):
    return c.parse(
        json.dumps(
            {
                "enabled": True,
                "models": [MODEL],
                "active_model": MODEL,
                "modules": modules,
            }
        ).encode()
    )


def build(h, operation, module, settings, **kwargs):
    cfg = maintenance.Config(
        enabled=True, project_sha256=P, operations=(operation,), **kwargs
    )
    return maintenance.Maintenance(
        h, cfg, policy({module: {"enabled": True, **settings}})
    )


def test_disabled_and_mismatched_policy(tmp_path):
    h = host(tmp_path)
    with pytest.raises(PermissionError):
        maintenance.Maintenance(h, maintenance.Config(), policy({}))
    with pytest.raises(PermissionError):
        maintenance.Maintenance(
            h, maintenance.Config(enabled=True, project_sha256="f" * 64), policy({})
        )
    with pytest.raises(PermissionError):
        maintenance.Maintenance(
            h,
            maintenance.Config(enabled=True, project_sha256=P),
            policy({"dashboard_auto": {"enabled": True}}),
        )
    assert not list(h.lifecycle.root.glob("maintenance-*"))


@pytest.mark.parametrize("operations", [["other"], ["memory", "memory"], "memory"])
def test_invalid_switches(operations):
    with pytest.raises(ValueError):
        maintenance.Config.from_mapping(
            {"enabled": True, "project_sha256": P, "operations": operations}
        )


def test_dashboard_persists_timing_across_restart(tmp_path):
    h = host(tmp_path)
    m = build(h, "dashboard_auto", "dashboard_auto", {"interval_seconds": 30})
    before = h.lifecycle.path.read_bytes()
    with pytest.raises(PermissionError):
        m.dashboard_refresh(DOC, now=100, authorized=False)
    assert not (h.lifecycle.root / "maintenance-dashboard").exists()
    assert m.dashboard_refresh(DOC, now=100, authorized=True)["status"] == "published"
    restored = build(h, "dashboard_auto", "dashboard_auto", {"interval_seconds": 30})
    assert (
        restored.dashboard_refresh(DOC, now=129, authorized=True)["status"] == "not_due"
    )
    assert (
        restored.dashboard_refresh(DOC, now=130, authorized=True)["status"]
        == "published"
    )
    assert h.lifecycle.path.read_bytes() == before
    assert not restored.dashboard_refresh(DOC, now=160, authorized=True)[
        "coverage_complete"
    ]


def test_memory_durable_and_dedup(tmp_path):
    h = host(tmp_path)
    m = build(h, "memory", "recovered", {"memory": True})
    with pytest.raises(FileNotFoundError):
        m.memory_recall("unknown", authorized=True)
    m.memory_init(authorized=True)
    with pytest.raises(FileExistsError):
        m.memory_init(authorized=True)
    assert m.memory_record(RECORD, authorized=True)["status"] == "recorded"
    m = build(h, "memory", "recovered", {"memory": True})
    assert m.memory_record(RECORD, authorized=True)["status"] == "already_recorded"
    with pytest.raises(ValueError):
        m.memory_record(RECORD | {"project_sha256": "f" * 64}, authorized=True)
    with pytest.raises(ValueError):
        m.memory_record(RECORD | {"commit": "a" * 40}, authorized=True)
    assert m.memory_recall("unknown", authorized=True)["occurrences"] == 1


def test_backup_preserves_journal_and_restore_review(tmp_path):
    h = host(tmp_path)
    src, out, commit = git_fixture(tmp_path)
    start(h)
    h.prepare(
        src,
        out,
        commit,
        "b",
        [Issue("1", ("a.py",))],
        operation_id="one",
        authorized=True,
    )
    store = tmp_path / "store"
    target = tmp_path / "target"
    for p in (store, target):
        p.mkdir(mode=0o700)
    m = build(
        h,
        "backup",
        "backup",
        {
            "paths": ["runner.json", "journal.sqlite3"],
            "allow_restore": True,
            "interval_seconds": 10,
        },
        backup_store=str(store),
    )
    with pytest.raises(PermissionError):
        m.backup_tick(now=100, authorized=True, quiescent=True)
    assert h.lifecycle.request("stop", h.status()["revision"], "2" * 32)
    before = h.lifecycle.path.read_bytes()
    result = m.backup_tick(now=100, authorized=True, quiescent=True)
    assert result["status"] == "saved"
    assert (
        m.backup_tick(now=109, authorized=True, quiescent=True)["status"] == "not_due"
    )
    with pytest.raises(ValueError):
        m.restore_review(
            store / result["archive"], "f" * 64, target, authorized=True, quiescent=True
        )
    restored = m.restore_review(
        store / result["archive"],
        result["sha256"],
        target,
        authorized=True,
        quiescent=True,
    )
    assert restored["status"] == "restored_for_review"
    assert not restored["resume_authorized"]
    assert (target / restored["directory"] / "runner.json").read_bytes() == before
    restored_journal = j.Journal(target / restored["directory"], configs()[3])
    assert restored_journal.status("one")["state"] == "completed"
    with pytest.raises(PermissionError, match="restored review copy"):
        runner.Runner(target / restored["directory"], *configs(), started=2)
    assert h.lifecycle.path.read_bytes() == before
    with pytest.raises(ValueError):
        m.restore_review(
            store / result["archive"],
            result["sha256"],
            h.lifecycle.root,
            authorized=True,
            quiescent=True,
        )


def test_backup_refuses_sidecars_and_unapproved_paths(tmp_path):
    h = host(tmp_path)
    store = tmp_path / "store"
    store.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        build(
            h,
            "backup",
            "backup",
            {"paths": ["runner.json", "journal.sqlite3", "token.txt"]},
            backup_store=str(store),
        )
    m = build(
        h,
        "backup",
        "backup",
        {"paths": ["runner.json", "journal.sqlite3"]},
        backup_store=str(store),
    )
    with pytest.raises(PermissionError):
        m.backup_tick(now=100, authorized=True, quiescent=False)
    sidecar = h.lifecycle.root / "maintenance-memory"
    sidecar.mkdir(mode=0o700)
    (sidecar / "errors.sqlite3-wal").touch(mode=0o600)
    with pytest.raises(PermissionError):
        m.backup_tick(now=100, authorized=True, quiescent=True)
    assert not list(store.iterdir())


def test_signed_audit_receipt_across_restart_and_replay(tmp_path):
    h = host(tmp_path)
    signer = Ed25519PrivateKey.generate()
    settings = {
        "reviewer_id": "reviewer",
        "model": "claude-review",
        "public_key_hex": signer.public_key()
        .public_bytes(Encoding.Raw, PublicFormat.Raw)
        .hex(),
        "scopes": ["regression"],
    }
    with pytest.raises(PermissionError):
        build(
            h,
            "independent_audit",
            "independent_audit",
            settings | {"allow_dispatch": True},
        )
    m = build(h, "independent_audit", "independent_audit", settings)
    result = m.audit_prepare(P, EVIDENCE, now=100, authorized=True)
    assert "approval_token" not in result
    key = result["request_sha256"]
    report = {
        "schema": "v3-audit-report/1",
        "request_sha256": key,
        "reviewer_id": "reviewer",
        "model": "claude-review",
        "completed_at": 101,
        "checks": {"regression": "pass"},
        "findings": [],
    }
    signature = signer.sign(audit.canonical(report)).hex()
    m = build(h, "independent_audit", "independent_audit", settings)
    with pytest.raises(ValueError):
        m.audit_accept(key, report, "f" * 128, P, EVIDENCE, now=102, authorized=True)
    with pytest.raises(ValueError):
        m.audit_accept(
            key, report, signature, P, {"diff": "a" * 64}, now=102, authorized=True
        )
    receipt = m.audit_accept(
        key, report, signature, P, EVIDENCE, now=102, authorized=True
    )
    assert receipt["signature_verified"] is True
    assert receipt["claude_execution_verified"] is receipt["production_ready"] is False
    with pytest.raises(ValueError):
        m.audit_accept(key, report, signature, P, EVIDENCE, now=103, authorized=True)


def test_live_requires_two_approvals_and_public_allowlist(tmp_path):
    h = host(tmp_path)
    src = tmp_path / "source"
    src.mkdir()
    (src / "requirements.txt").write_text("demo==1.0\nprivate-package==2.0\n")
    m = build(
        h,
        "dependencies_live",
        "dependencies_live",
        {
            "allow_network": True,
            "public_packages": ["PyPI:demo"],
            "registry_enabled": False,
        },
    )
    transport = Mock(return_value={})
    for auth, network in ((False, True), (True, False)):
        with pytest.raises(PermissionError):
            m.dependencies_live(
                src, authorized=auth, authorize_network=network, transport=transport
            )
    transport.assert_not_called()
    result = m.dependencies_live(
        src, authorized=True, authorize_network=True, transport=transport
    )
    assert result["requests_attempted"] == 1
    assert "private-package" not in str(transport.call_args_list)
    assert result["security_qualification_complete"] is False


def test_migration_preserves_issue_reservations_and_old_runner_refuses(tmp_path):
    h = host(tmp_path)
    src, out, commit = git_fixture(tmp_path)
    start(h)
    h.prepare(
        src,
        out,
        commit,
        "b",
        [Issue("1", ("a.py",))],
        operation_id="one",
        authorized=True,
    )
    args = inspection_configs("architecture")
    with pytest.raises(PermissionError):
        h.migrate_inspections(
            *args[:3],
            expected_revision=h.status()["revision"],
            authorized=True,
            quiescent=True,
        )
    assert h.lifecycle.request("stop", h.status()["revision"], "2" * 32)
    revision = h.status()["revision"]
    with pytest.raises(PermissionError):
        h.migrate_inspections(
            *args[:3], expected_revision=revision - 1, authorized=True, quiescent=True
        )
    with pytest.raises(ValueError):
        h.migrate_inspections(
            replace(args[0], project_sha256="f" * 64),
            *args[1:3],
            expected_revision=revision,
            authorized=True,
            quiescent=True,
        )
    before = h.journal.status("one")
    result = h.migrate_inspections(
        *args[:3], expected_revision=revision, authorized=True, quiescent=True
    )
    assert result["state"] == "stopped" and result["revision"] == revision + 1
    with pytest.raises(ValueError):
        h.status()
    new = runner.Runner(h.lifecycle.root, *args, started=2)
    assert new.journal.status("one") == before
    assert (
        new.inspect_local("architecture", source=src, authorized=True)["status"]
        == "INSPECTED"
    )
    assert new.lifecycle.request("start", new.status()["revision"], "3" * 32)
    with pytest.raises(j.DuplicateIssue):
        new.prepare(
            src,
            out,
            commit,
            "b2",
            [Issue("1", ("a.py",))],
            operation_id="two",
            authorized=True,
        )


def test_migration_pending_and_maintenance_exclusive(tmp_path):
    h = host(tmp_path)
    m = build(h, "dashboard_auto", "dashboard_auto", {})
    args = inspection_configs("architecture")
    with h.lifecycle.lock("telegram.lock"):
        with pytest.raises(BlockingIOError):
            m.dashboard_refresh(DOC, now=100, authorized=True)
        with pytest.raises(BlockingIOError):
            h.migrate_inspections(
                *args[:3],
                expected_revision=h.status()["revision"],
                authorized=True,
                quiescent=True,
            )

    def interrupted():
        raise RuntimeError("synthetic interrupted operation")

    with pytest.raises(RuntimeError):
        h.journal.execute(
            interrupted,
            operation_id="pending",
            operation="recovered",
            config_sha256=h.facade.status()["config_sha256"],
            request_sha256="b" * 64,
            authorized=True,
            issue_group=j.IssueGroup(P, ("issue-x",)),
        )
    assert h.journal.pending()[0]["state"] == "uncertain"
    with pytest.raises(PermissionError):
        m.dashboard_refresh(DOC, now=100, authorized=True)
    with pytest.raises(PermissionError):
        h.migrate_inspections(
            *args[:3], expected_revision=0, authorized=True, quiescent=True
        )
    assert h.status()["revision"] == 0
    assert h.journal.status("pending")["state"] == "uncertain"


def test_cli_dashboard_with_private_documents(tmp_path, capsys):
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
            "operations": ["dashboard_auto"],
        },
        "maintenance-central": json.loads(
            policy({"dashboard_auto": {"enabled": True}}).canonical
        ),
    }
    for name, value in values.items():
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(value))
        path.chmod(0o600)
        args += ["--" + name, str(path)]
    doc = tmp_path / "history.json"
    doc.write_text(json.dumps(DOC))
    doc.chmod(0o600)
    command = args + ["dashboard", "--document", str(doc)]
    assert maintenance.main(command) == 2
    assert not (p / "maintenance-dashboard").exists()
    capsys.readouterr()
    assert maintenance.main(command + ["--authorize"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["result"]["status"] == "published"
    assert payload["inference_authorized"] is False


def test_migration_cannot_change_existing_module(tmp_path):
    h = host(tmp_path)
    cfg, central, policy, _ = inspection_configs("architecture")
    raw = json.loads(central.canonical)
    raw["modules"]["recovered"]["git_workers"] = 1
    bad = c.parse(json.dumps(raw).encode())
    with pytest.raises(ValueError):
        h.migrate_inspections(
            cfg, bad, policy, expected_revision=0, authorized=True, quiescent=True
        )
    assert h.status()["revision"] == 0
