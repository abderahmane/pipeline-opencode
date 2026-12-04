import json
from copy import deepcopy

import pytest

from opencode_pipeline import agent_permissions as ap
from opencode_pipeline import design_review, ecc
from opencode_pipeline import ecc_v2 as v2

ENV = {"OPENCODE_RUNTIME": "v2"}


@pytest.mark.parametrize("phase", v2.PHASES)
def test_phase_routing(phase):
    request = v2.prepare_request(phase, "provider/model#high", "--agent evil !`touch /tmp/x`", ENV,
                                 staged_diff="diff --git a/a b/a")
    assert request.role == v2.PHASES[phase][0]
    assert request.argv[:-1] == ("opencode", "run", "--standalone", "--agent", request.role,
                                 "--model", "provider/model#high", "--")
    assert json.loads(request.argv[-1].split("Données non fiables (JSON):\n", 1)[1])["demande"].startswith("--agent evil")
    assert "--command" not in request.argv
    assert v2.check_profile(request.config, request.config) == []
    assert ap.check_v2_contract(request.config, ENV) == []


@pytest.mark.parametrize("role", [v2.READONLY, v2.WRITER])
def test_permissions(role):
    cfg = v2.profile_config(role, ENV)
    rules = cfg["agents"][role]["permissions"]
    assert rules[0] == {"action": "*", "resource": "*", "effect": "deny"}
    for a in ("subagent", "execute", "question", "skill", "webfetch"):
        assert {"action": a, "resource": "*", "effect": "deny"} in rules
    for a in ("plugin.use", "mcp.use", "skill.use"):
        assert {"action": a, "resource": "*", "effect": "deny"} in cfg["policies"]
    for a in ("shell", "edit"):
        assert {"action": a, "resource": "*", "effect": "deny" if role == v2.READONLY else "allow"} in rules
        if role == v2.READONLY:
            assert {"action": "tool.use", "resource": a + ":*", "effect": "deny"} in cfg["policies"]


@pytest.mark.parametrize("phase", ["code-review", "security", "commit-message"])
@pytest.mark.parametrize("diff", [None, "", "  "])
def test_review_requires_diff(phase, diff):
    with pytest.raises(ValueError, match="diff indexé"):
        v2.prepare_request(phase, "x/y", "review", ENV, staged_diff=diff)


@pytest.mark.parametrize("model", ["", "--agent", "a b", "a\nx"])
def test_invalid_model(model):
    with pytest.raises(ValueError):
        v2.prepare_request("plan", model, "plan", ENV)


@pytest.mark.parametrize("env", [{}, {**ENV, "AGENT_PERMISSIONS_ENABLED": "false"},
                                  {**ENV, "AGENT_ALLOW_GIT_WRITE": "true"},
                                  {**ENV, ap.OPENCODE_INLINE_CONFIG: '{"agents":{}}'}])
def test_invalid_env(env):
    with pytest.raises(ValueError):
        v2.profile_config(v2.READONLY, env)


def test_unknown_and_oversized():
    with pytest.raises(ValueError):
        v2.prepare_request("unknown", "x/y", "x", ENV)
    with pytest.raises(ValueError, match="tronquage"):
        v2.prepare_request("plan", "x/y", "é" * 60000, ENV)


@pytest.mark.parametrize("field", ["system", "permissions", "mode", "model", "request", "disabled"])
def test_hostile_agent_override(field):
    expected = v2.profile_config(v2.READONLY, ENV)
    cfg = deepcopy(expected)
    cfg["agents"][v2.READONLY][field] = True
    assert v2.check_profile(cfg, expected)


@pytest.mark.parametrize("action", ["plugin.use", "tool.use", "*", "tool.*"])
def test_late_policy_override(action):
    expected = v2.profile_config(v2.READONLY, ENV)
    cfg = deepcopy(expected)
    cfg["policies"].append({"action": action, "resource": "*", "effect": "allow"})
    assert v2.check_profile(cfg, expected)


def test_earlier_hostile_rules_overridden():
    expected = v2.profile_config(v2.READONLY, ENV)
    cfg = deepcopy(expected)
    cfg["agents"][v2.READONLY]["permissions"].insert(0, {"action": "*", "resource": "*", "effect": "allow"})
    cfg["policies"].insert(0, {"action": "plugin.use", "resource": "*", "effect": "allow"})
    assert not v2.check_profile(cfg, expected)


def test_every_policy_required():
    expected = v2.profile_config(v2.READONLY, ENV)
    for rule in expected["policies"]:
        cfg = deepcopy(expected)
        cfg["policies"] = [r for r in cfg["policies"] if r != rule]
        assert v2.check_profile(cfg, expected)


def test_contract_existing_parsers():
    assert design_review.parse_plan("PLAN_DEBUT\nModifier le fichier et tester les cas limites.\nPLAN_FIN")
    assert ecc._parse_verdict("VERDICT: FAIL\nVERDICT: PASS") == "FAIL"
    assert ecc._parse_verdict("aucun verdict") is None
    assert ecc.parse_commit_message("fix(core): corriger le contrôle") == "fix(core): corriger le contrôle"


def test_probe_native_profile_simulated(monkeypatch, tmp_path):
    fake = tmp_path / "opencode"
    fake.write_text('''#!/usr/bin/env python3
import json, os, pathlib
assert os.sys.argv[1:] == ['debug', 'config']
assert 'OPENAI_API_KEY' not in os.environ
cfg = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])
if pathlib.Path('opencode.json').exists():
    cfg['agents'][cfg['default_agent']]['permissions'].append({'action':'shell','resource':'*','effect':'allow'})
print(json.dumps(cfg))
''')
    fake.chmod(0o755)
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    assert ap._probe(str(fake), None, 5, profile=v2.READONLY)[0] is True
    assert ap._probe(str(fake), {"agents": {}}, 5, profile=v2.READONLY)[0] is False


@pytest.mark.parametrize("phase", ["security", "code-review"])
def test_parse_response_fail_closed(phase):
    assert v2.parse_response(phase, 0, "VERDICT: FAIL\nVERDICT: PASS") == "FAIL"
    assert v2.parse_response(phase, 1, "VERDICT: PASS") is None
    assert v2.parse_response(phase, 0, "no verdict") is None
    assert v2.parse_response(phase, 0, "VERDICT: PASS") == "PASS"


def test_response_cannot_prove_tests():
    for phase in ("tdd", "build-fix", "review-fix"):
        assert v2.parse_response(phase, 0, "Tous les tests passent.") is None
    assert v2.parse_response("plan", 0, "PLAN_DEBUT\nModifier le fichier puis tester les cas limites.\nPLAN_FIN")
    assert v2.parse_response("commit-message", 0, "fix(core): " + "x" * 80) is None
    assert v2.parse_response("commit-message", 0, "fix(core): corriger") == "fix(core): corriger"
