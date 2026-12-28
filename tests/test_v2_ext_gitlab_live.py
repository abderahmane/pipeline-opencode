import argparse
from dataclasses import replace

import pytest

from scripts import v2_ext_gitlab_live as pilot


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    args = argparse.Namespace(state_dir=tmp_path, qualification_dir=tmp_path,
        qualification_sha256="a"*64, issue=1, run_name="test", command="preflight",
        calls=12, test_timeout=120, confirm_free_only=True, exclusive_gateway=True,
        authorize_external_processing=True)
    policy = pilot.Policy(enabled=True, legacy_dual_model=True)
    proposal = {"new_tests": ["tests/test_regression.py"], "commit": "b"*40}
    args.approve = pilot.candidate.fingerprint(proposal)
    calls = []
    monkeypatch.setattr(pilot, "Docker", lambda: object())
    monkeypatch.setattr(pilot.qualified, "load", lambda *a: calls.append("runtime"))
    monkeypatch.setattr(pilot.actions, "settings", lambda env: {"base": "https://gitlab.com"})
    monkeypatch.setattr(pilot, "GitLab", lambda *a: object())
    monkeypatch.setattr(pilot.candidate, "preview", lambda *a, **kw: proposal)
    monkeypatch.setattr(pilot, "quota_check", lambda *a: {"remaining": 50})
    class Admin:
        def __init__(self, port):
            assert port == 3001
        def login(self, password):
            assert password == "gateway-secret"
            calls.append("login")
    monkeypatch.setattr(pilot, "Admin", Admin)
    monkeypatch.setattr(pilot.transport, "readback", lambda a: calls.append("readback"))
    monkeypatch.setattr(pilot, "inspect_target", lambda *a: calls.append("target") or {"baseline": "PASS"})
    def dispatch(*a):
        calls.append("live")
        return {"status": "PASS", "published": False, "production_ready": False, "free_proven": False}
    monkeypatch.setattr(pilot.private, "dispatch", dispatch)
    return args, policy, calls, proposal


def execute(args, policy):
    return pilot.run(args, policy, {}, "forge-secret", "gateway-secret")


def live(policy):
    return replace(policy, live_enabled=True, account_policy="operator-confirmed-free")


def test_disabled_and_strict_defaults(scenario):
    args, policy, calls, _ = scenario
    assert execute(args, pilot.Policy())["stage"] == "host"
    args.command = "run"
    assert execute(args, policy)["reason"] == "gitlab-pilot-live-disabled"
    assert not calls
    with pytest.raises(ValueError):
        replace(policy, live_enabled=True)


def test_preflight_never_calls_engine(scenario):
    args, policy, calls, _ = scenario
    report = execute(args, policy)
    assert report["status"] == "PREFLIGHT_PASS"
    assert report["provider_called"] is False and report["free_proven"] is False
    assert calls == ["runtime", "login", "readback", "target"]


def test_live_dispatch_only_after_all_checks(scenario):
    args, policy, calls, _ = scenario
    args.command = "run"
    assert execute(args, live(policy))["status"] == "PASS"
    assert calls == ["runtime", "login", "readback", "target", "live"]


@pytest.mark.parametrize("flag", ["confirm_free_only", "exclusive_gateway", "authorize_external_processing"])
def test_live_needs_explicit_consent(scenario, flag):
    args, policy, calls, _ = scenario
    args.command = "run"
    setattr(args, flag, False)
    assert execute(args, live(policy))["stage"] == "host"
    assert not calls


def test_changed_issue_refused_before_gateway(scenario):
    args, policy, calls, proposal = scenario
    args.command = "run"
    proposal["commit"] = "c"*40
    assert execute(args, live(policy))["reason"] == "gitlab-pilot-approval-changed"
    assert calls == ["runtime"]


def test_gateway_or_baseline_block_before_engine(scenario, monkeypatch):
    args, policy, calls, _ = scenario
    args.command = "run"
    def fail(*a):
        raise ValueError("gitlab-pilot-baseline-tests-not-green")
    monkeypatch.setattr(pilot, "inspect_target", fail)
    report = execute(args, live(policy))
    assert report["stage"] == "repository-and-tests"
    assert report["provider_called"] is False
    assert "live" not in calls


def test_live_error_is_uncertain_and_redacted(scenario, monkeypatch):
    args, policy, _, _ = scenario
    args.command = "run"
    def fail(*a):
        raise RuntimeError("gateway-secret")
    monkeypatch.setattr(pilot.private, "dispatch", fail)
    report = execute(args, live(policy))
    assert report["stage"] == "live-candidate"
    assert report["provider_called"] is None
    assert "gateway-secret" not in str(report)


def test_exclusive_lock(tmp_path):
    tmp_path.chmod(0o700)
    with pilot.exclusive(tmp_path):
        with pytest.raises(BlockingIOError), pilot.exclusive(tmp_path):
            pass


def test_quota_real_local_ledger(tmp_path):
    tmp_path.chmod(0o700)
    assert pilot.quota_check(tmp_path, 12)["required_max_calls"] == 48
    with pytest.raises(ValueError):
        pilot.quota_check(tmp_path, 13)
    quota = pilot.ProbeQuota(tmp_path / "quota")
    route = pilot.Route("freellmapi", "groq", "openai/gpt-oss-20b", "openai/gpt-oss-20b", 3001, True)
    for _ in range(3):
        quota.reserve(route, native=True)
    with pytest.raises(ValueError):
        pilot.quota_check(tmp_path, 12)


def test_publication_and_replay_refused(scenario):
    args, policy, calls, _ = scenario
    args.command = "publish-draft"
    assert execute(args, live(policy))["stage"] == "host"
    assert not calls
    args.command = "run"
    consents = args.state_dir / "consents"
    consents.mkdir(mode=0o700)
    (consents / (args.approve + ".json")).write_text("{}")
    report = execute(args, live(policy))
    assert report["reason"] == "gitlab-pilot-consent-already-used"
    assert calls == ["runtime"]
