"""Actual local Git runner, fake Telegram transport and fail-closed model gate."""

import json
from dataclasses import asdict
from unittest.mock import patch

import pytest

from opencode_pipeline.v2_real_git import git
from scripts import v2_ext_activation as activation
from scripts import v2_ext_central_config as c
from scripts import v2_ext_operational_runner as runner
from scripts import v2_ext_orchestrator as o
from scripts import v2_ext_transaction_journal as j
from scripts.v2_ext_recovered_lots import Issue

P = "a" * 64
MODEL = "opencode/big-pickle"


def configs(tg=False, cycles=2):
    modules = {"recovered": {"enabled": True, "parallel": True}}
    ops = ["recovered"]
    if tg:
        modules["telegram_control"] = {
            "enabled": True,
            "operator_id": 123,
            "allowed_actions": ["start", "pause", "resume", "stop"],
        }
        ops.append("telegram_control")
    central = c.parse(
        json.dumps(
            {
                "enabled": True,
                "models": [MODEL],
                "active_model": MODEL,
                "modules": modules,
            }
        ).encode()
    )
    return (
        runner.Config(
            enabled=True,
            local_git=True,
            telegram_poll=tg,
            project_sha256=P,
            poll_cycles=cycles,
        ),
        central,
        o.Config(enabled=True, operations=tuple(ops)),
        j.Config(enabled=True, operations=("recovered",), deduplicate_issues=True),
    )


def root(tmp_path):
    p = tmp_path / "state"
    p.mkdir(mode=0o700)
    return p


def start(r):
    assert r.lifecycle.request("start", r.status()["revision"], "1" * 32)


def git_fixture(tmp_path):
    src, out = tmp_path / "source", tmp_path / "out"
    src.mkdir()
    out.mkdir(mode=0o700)
    git(src, "init")
    (src / "a.py").write_text("a=1\n")
    git(src, "add", "a.py")
    git(src, "commit", "-m", "base")
    return src, out, git(src, "rev-parse", "HEAD").decode().strip()


def test_disabled_and_single_model_gate(tmp_path):
    p = root(tmp_path)
    _, c2, c3, c4 = configs()
    with pytest.raises(PermissionError):
        runner.Runner(p, runner.Config(), c2, c3, c4, create=True, started=1)
    assert not list(p.iterdir())
    with pytest.raises(PermissionError, match="one explicit"):
        runner.single_model(
            c.parse(b'{"enabled":true,"active_model":"opencode/big-pickle"}')
        )
    with pytest.raises(PermissionError, match="zero-spend"):
        runner.refuse_inference(c2, "public-edit")
    with pytest.raises(PermissionError, match="single central model"):
        runner.refuse_inference(c2, "private-issue")


def test_real_git_admission_pause_restart_and_dedup(tmp_path):
    p = root(tmp_path)
    src, out, commit = git_fixture(tmp_path)
    args = configs()
    r = runner.Runner(p, *args, create=True, started=1)
    with pytest.raises(PermissionError):
        r.prepare(
            src,
            out,
            commit,
            "b1",
            [Issue("1", ("a.py",))],
            operation_id="a",
            authorized=True,
        )
    start(r)
    assert (
        r.prepare(
            src,
            out,
            commit,
            "b1",
            [Issue("1", ("a.py",))],
            operation_id="a",
            authorized=True,
        )["status"]
        == "prepared"
    )
    assert (out / "b1" / "1" / "a.py").read_text() == "a=1\n"
    r = runner.Runner(p, *args, started=2)
    with pytest.raises(j.DuplicateIssue):
        r.prepare(
            src,
            out,
            commit,
            "b2",
            [Issue("1", ("a.py",))],
            operation_id="b",
            authorized=True,
        )
    assert r.status()["state"] == "running"
    assert not (out / "b2").exists()
    snap = r.status()
    assert r.lifecycle.request("pause", snap["revision"], "2" * 32)
    with pytest.raises(PermissionError):
        r.prepare(
            src,
            out,
            commit,
            "b3",
            [Issue("2", ("a.py",))],
            operation_id="c",
            authorized=True,
        )
    assert r.journal.status("c") is None
    assert not r.lifecycle.request("resume", snap["revision"], "3" * 32)
    assert r.lifecycle.request("resume", r.status()["revision"], "3" * 32)
    assert r.lifecycle.request("stop", r.status()["revision"], "4" * 32)
    assert r.status()["state"] == "stopped"
    assert r.status()["inference_authorized"] is False


def test_failure_and_restart_never_replays(tmp_path):
    p = root(tmp_path)
    args = configs()
    r = runner.Runner(p, *args, create=True, started=1)
    start(r)

    def fail():
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        r.lifecycle.execute(fail)
    r = runner.Runner(p, *args, started=2)
    assert r.status()["state"] == "blocked"
    assert not r.lifecycle.request("start", r.status()["revision"], "2" * 32)


def test_readback_interruption_marker(tmp_path):
    p = root(tmp_path)
    args = configs()
    r = runner.Runner(p, *args, create=True, started=1)
    start(r)
    with r.lifecycle.lock():
        row = r.lifecycle._read()
        row["active"] = True
        r.lifecycle._write(row)
    r = runner.Runner(p, *args, started=2)
    assert r.status()["state"] == "blocked"


def test_telegram_fake_confirmed_start_and_single_consumer(tmp_path):
    p = root(tmp_path)
    r = runner.Runner(p, *configs(True), create=True, started=100)

    class API:
        def __init__(self):
            self.sent = []
            self.polls = 0

        def call(self, method, params):
            if method == "sendMessage":
                self.sent.append(params["text"])
                return {"message_id": 1}
            assert method == "getUpdates"
            self.polls += 1
            text = (
                "/lancer"
                if self.polls == 1
                else "/confirmer " + self.sent[-1].split()[-1]
            )
            return [
                {
                    "update_id": self.polls,
                    "message": {
                        "from": {"id": 123, "is_bot": False},
                        "chat": {"id": 123, "type": "private"},
                        "date": 101,
                        "text": text,
                    },
                }
            ]

    api = API()
    with pytest.raises(PermissionError):
        r.poll(api, authorized=False, clock=lambda: 101)
    assert api.polls == 0
    with r.lifecycle.lock("telegram.lock"):
        with pytest.raises(BlockingIOError):
            r.poll(api, authorized=True, clock=lambda: 101)
    assert r.poll(api, authorized=True, clock=lambda: 101) == 3
    assert r.status()["state"] == "running"
    assert "enregistrée" in api.sent[-1]
    assert not r.lifecycle.request("pause", 0, "8" * 32)


def test_activation_strict_never_dispatches(tmp_path):
    p = tmp_path / "central.json"
    p.write_bytes(configs()[1].canonical)
    p.chmod(0o600)
    with (
        patch.object(activation.v2_ext_runner_resume, "clean_tree", return_value="f" * 40),
        patch.object(activation, "dispatch") as call,
    ):
        result = activation.main(
            [
                "--policy-dir",
                str(tmp_path / "policy"),
                "--strict-central-config",
                str(p),
                "run",
                "public-edit",
            ]
        )
        assert result == 2
        call.assert_not_called()


def test_cli_init_control_status(tmp_path):
    p = root(tmp_path)
    cfg, c2, c3, c4 = configs()
    docs = {
        "config": asdict(cfg),
        "central": json.loads(c2.canonical),
        "orchestrator": asdict(c3),
        "journal": asdict(c4),
    }
    args = ["--root", str(p)]
    for name, body in docs.items():
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        args += ["--" + name, str(path)]
    assert runner.main([*args, "init"]) == 0
    assert runner.main([*args, "control", "start"]) == 2
    assert runner.main([*args, "control", "start", "--authorize"]) == 0
    assert runner.main([*args, "status"]) == 0
    src, out, commit = git_fixture(tmp_path)
    issues = tmp_path / "issues.json"
    issues.write_text('[{"issue_id":"17","paths":["a.py"]}]')
    issues.chmod(0o600)
    assert (
        runner.main(
            [
                *args,
                "prepare",
                "--source",
                str(src),
                "--out",
                str(out),
                "--commit",
                commit,
                "--batch",
                "batch",
                "--operation-id",
                "op",
                "--issues",
                str(issues),
                "--authorize",
            ]
        )
        == 0
    )
    assert (out / "batch" / "17" / "a.py").is_file()


def test_strict_direct_and_private_cli_block_before_provider(tmp_path):
    from scripts import v2_ext_direct, v2_ext_routed_issue

    path = tmp_path / "central.json"
    path.write_bytes(configs()[1].canonical)
    path.chmod(0o600)
    a = ["run-public-candidate"]
    for field in (
        "source",
        "out",
        "key-file",
        "task-file",
        "lock",
        "seccomp",
        "scanner",
        "scanner-sha256",
        "commit",
        "egress-network",
        "proxy-image",
        "allow",
    ):
        a.extend(["--" + field, "unused"])
    a += ["--strict-central-config", str(path)]
    with patch.object(v2_ext_direct, "run_candidate") as mock:
        assert v2_ext_direct.main(a) == 1
        assert v2_ext_direct.main(a[:-2]) == 1
        mock.assert_not_called()
    a = [
        "--state-dir",
        "unused",
        "--run-name",
        "test",
        "--issue",
        "1",
        "--qualification-dir",
        "unused",
        "--qualification-sha256",
        P,
        "--routing-input",
        "unused",
        "--routing-ledger",
        "unused",
        "--routing-approve",
        P,
        "--strict-central-config",
        str(path),
        "run",
        "--approve",
        P,
        "--authorize-external-processing",
        "--exclusive-gateway",
        "--confirm-free-only",
    ]
    with patch.object(v2_ext_routed_issue, "run") as mock:
        assert v2_ext_routed_issue.main(a) == 2
        index = a.index("--strict-central-config")
        assert v2_ext_routed_issue.main(a[:index] + a[index + 2 :]) == 2
        mock.assert_not_called()


@pytest.mark.parametrize("outcome", ["completed", "not_executed"])
def test_reconcile_interrupted_batch_keeps_reservations(tmp_path, outcome):
    p = root(tmp_path)
    src, out, commit = git_fixture(tmp_path)
    args = configs()
    r = runner.Runner(p, *args, create=True, started=1)
    start(r)
    with patch.object(r.facade, "recovered_prepare_batch", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            r.prepare(
                src,
                out,
                commit,
                "b1",
                [Issue("1", ("a.py",))],
                operation_id="a",
                authorized=True,
            )
    r = runner.Runner(p, *args, started=2)
    assert r.status()["state"] == "blocked"
    rev = r.status()["revision"]
    kwargs = dict(
        outcome=outcome,
        evidence_sha256=P,
        expected_revision=rev,
        authorized=True,
        quiescent=True,
    )
    for changes in (
        {"authorized": False},
        {"quiescent": False},
        {"expected_revision": rev - 1},
        {"evidence_sha256": "invalid"},
    ):
        with pytest.raises(PermissionError):
            r.reconcile("a", **{**kwargs, **changes})
    with pytest.raises(PermissionError):
        r.reconcile("wrong", **kwargs)
    assert r.journal.status("a")["state"] == "uncertain"
    r.reconcile("a", **kwargs)
    assert r.status()["state"] == "stopped"
    assert r.journal.status("a")["state"] == "reconciled_" + outcome
    assert r.journal.issue_status(P, "1")["retry_allowed"] is False
    with pytest.raises(PermissionError):
        r.reconcile("a", **kwargs)
    assert r.lifecycle.request("start", r.status()["revision"], "9" * 32)
    with pytest.raises(j.DuplicateIssue):
        r.prepare(
            src,
            out,
            commit,
            "b2",
            [Issue("1", ("a.py",))],
            operation_id="b",
            authorized=True,
        )
    assert not (out / "b2").exists()


def test_legacy_interruption_without_identity_stays_blocked(tmp_path):
    r = runner.Runner(root(tmp_path), *configs(), create=True, started=1)
    start(r)
    with r.lifecycle.lock():
        row = r.lifecycle._read()
        row["active"] = True
        r.lifecycle._write(row)
    rev = r.status()["revision"]
    with pytest.raises(PermissionError):
        r.reconcile(
            "a",
            outcome="completed",
            evidence_sha256=P,
            expected_revision=rev,
            authorized=True,
            quiescent=True,
        )
    assert r.status()["state"] == "blocked"


def test_default_python_dispatches_require_strict_policy():
    import argparse

    from scripts import v2_ext_direct, v2_ext_routed_issue

    with pytest.raises(PermissionError, match="strict central configuration"):
        v2_ext_direct.run_candidate(argparse.Namespace())
    with pytest.raises(PermissionError, match="strict central configuration"):
        v2_ext_routed_issue.run(argparse.Namespace(), {}, {}, "", "", now=1)


def test_reconcile_after_interruption_between_journal_and_runner(tmp_path):
    p = root(tmp_path)
    src, out, commit = git_fixture(tmp_path)
    args = configs()
    r = runner.Runner(p, *args, create=True, started=1)
    start(r)
    with patch.object(r.facade, "recovered_prepare_batch", side_effect=RuntimeError):
        with pytest.raises(RuntimeError):
            r.prepare(
                src,
                out,
                commit,
                "batch",
                [Issue("1", ("a.py",))],
                operation_id="a",
                authorized=True,
            )
    rev = r.status()["revision"]
    options = dict(
        outcome="completed",
        evidence_sha256=P,
        expected_revision=rev,
        authorized=True,
        quiescent=True,
    )
    with patch.object(r.lifecycle, "_write", side_effect=OSError):
        with pytest.raises(OSError):
            r.reconcile("a", **options)
    assert r.journal.status("a")["state"] == "reconciled_completed"
    r = runner.Runner(p, *args, started=2)
    with pytest.raises(PermissionError):
        r.reconcile("a", **{**options, "outcome": "not_executed"})
    r.reconcile("a", **options)
    assert r.status()["state"] == "stopped"


def inspection_configs(*operations):
    cfg, central, policy, journal = configs()
    values = json.loads(central.canonical)
    for op in operations:
        values["modules"][op] = {"enabled": True}
    return (
        runner.Config.from_mapping(
            {**asdict(cfg), "inspection_operations": list(operations)}
        ),
        c.parse(json.dumps(values).encode()),
        o.Config(enabled=True, operations=policy.operations + operations),
        journal,
    )


@pytest.mark.parametrize(
    "invalid", [["unknown"], ["architecture", "architecture"], "architecture", [True]]
)
def test_inspections_strict_config(invalid):
    with pytest.raises(ValueError):
        runner.Config.from_mapping({"inspection_operations": invalid})
    with pytest.raises(ValueError):
        runner.Config.from_mapping(
            {"enabled": True, "project_sha256": P, "inspection_operations": invalid}
        )


def test_inspection_default_preserves_c8_binding(tmp_path):
    from scripts import v2_ext_routing as routing

    cfg, central, policy, journal = configs()
    args = (cfg, central, policy, journal)
    p = root(tmp_path)
    r = runner.Runner(p, *args, create=True, started=1)
    old = asdict(cfg)
    old.pop("inspection_operations")
    assert r.lifecycle.binding == routing.fingerprint(
        {
            "runner": old,
            "central": central.digest,
            "orchestrator": asdict(policy),
            "journal": asdict(journal),
        }
    )
    with pytest.raises(PermissionError):
        r.inspect_local("architecture", source=tmp_path, authorized=True)
    with pytest.raises(ValueError):
        runner.Runner(p, *inspection_configs("architecture"), started=1)


def test_real_local_inspections_no_state_change(tmp_path):
    p = root(tmp_path)
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.py").write_text("import json\n")
    (source / "requirements.txt").write_text("packaging==25.0\n")
    ops = (
        "architecture",
        "architecture_advanced",
        "dependencies",
        "performance",
        "selection",
        "provider_health",
    )
    r = runner.Runner(p, *inspection_configs(*ops), create=True, started=1)
    before = {f.name: f.read_bytes() for f in p.iterdir()}
    for op in ops[:3]:
        result = r.inspect_local(op, source=source, authorized=True)
        assert result["status"] == "INSPECTED"
        assert isinstance(result["result"], dict)
        assert result["inference_authorized"] is False
    document = {"schema": "v3-performance-events/1", "events": []}
    assert (
        r.inspect_local("performance", document=document, now=100, authorized=True)[
            "result"
        ]["input_events"]
        == 0
    )
    assert (
        r.inspect_local(
            "selection", document=document, quotas={}, now=100, authorized=True
        )["result"]["recommended_model"]
        is None
    )
    result = r.inspect_local(
        "provider_health",
        document=document,
        quotas={},
        now=100,
        revision="r1",
        authorized=True,
    )
    assert result["result"]["status"] == "coverage_incomplete"
    assert result["production_ready"] is False
    assert {f.name: f.read_bytes() for f in p.iterdir()} == before
    with pytest.raises(PermissionError):
        r.inspect_local("architecture", source=source, authorized=False)
    with pytest.raises(ValueError):
        r.inspect_local("architecture", source=source, now=100, authorized=True)
    with pytest.raises(ValueError):
        r.inspect_local("architecture", source=tmp_path, authorized=True)
    link = tmp_path / "alias"
    link.symlink_to(source, target_is_directory=True)
    with pytest.raises(ValueError):
        r.inspect_local("architecture", source=link, authorized=True)
    with r.lifecycle.lock():
        with pytest.raises(BlockingIOError):
            r.inspect_local("architecture", source=source, authorized=True)
    with r.lifecycle.lock():
        row = r.lifecycle._read()
        row["state"] = "blocked"
        r.lifecycle._write(row)
    with pytest.raises(PermissionError):
        r.inspect_local("architecture", source=source, authorized=True)


def test_inspection_allowlists_must_match(tmp_path):
    cfg, central, policy, journal = inspection_configs("architecture")
    with pytest.raises(PermissionError):
        runner.Runner(
            root(tmp_path),
            cfg,
            central,
            o.Config(enabled=True, operations=("recovered",)),
            journal,
            create=True,
            started=1,
        )


def test_inspection_cli(tmp_path, capsys):
    cfg, central, policy, journal = inspection_configs("performance")
    args = ["--root", str(root(tmp_path))]
    for name, body in (
        ("config", asdict(cfg)),
        ("central", json.loads(central.canonical)),
        ("orchestrator", asdict(policy)),
        ("journal", asdict(journal)),
    ):
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        args += ["--" + name, str(path)]
    assert runner.main([*args, "init"]) == 0
    capsys.readouterr()
    doc = tmp_path / "sensitive-file-name.json"
    command = [
        *args,
        "inspect-local",
        "performance",
        "--document",
        str(doc),
        "--now",
        "100",
    ]
    assert runner.main(command) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "not-authorized"
    assert runner.main([*command, "--authorize"]) == 2
    output = capsys.readouterr().out
    assert "sensitive-file-name" not in output
    assert json.loads(output)["error_code"] == "missing-file"
    doc.write_text('{"schema":"v3-performance-events/1","events":[]}')
    doc.chmod(0o600)
    assert runner.main([*command, "--authorize"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["result"]["input_events"] == 0
    assert payload["production_ready"] is False


def test_health_dependency_refused_before_initializing_state(tmp_path):
    p = root(tmp_path)
    # Central health itself requires selection enabled, not just runner admission.
    cfg, central, policy, journal = inspection_configs("selection", "provider_health")
    del policy
    with pytest.raises(ValueError):
        runner.Runner(
            p,
            runner.Config.from_mapping(
                {**asdict(cfg), "inspection_operations": ["provider_health"]}
            ),
            central,
            o.Config(enabled=True, operations=("recovered", "provider_health")),
            journal,
            create=True,
            started=1,
        )
    assert not list(p.iterdir())
