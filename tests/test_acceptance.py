"""Critères d'acceptation : extraction, verdict, porte avant commit (verify -> fix -> retest, échec fermé)."""
from __future__ import annotations

import json

from opencode_pipeline import acceptance as acc
from opencode_pipeline import autocorrect as ac
from opencode_pipeline import config as cfg
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.gitlab_client import extract_acceptance_criteria

C1, C2 = acc.Criterion(7, 1, "Le bouton est désactivé"), acc.Criterion(7, 2, "Un test couvre le cas vide")


def verdict(*entries):
    return "blabla\n" + acc.MARKER + " " + json.dumps({"criteres": [
        {"id": i, "statut": s, "preuve": p} for i, s, p in entries]})


def make_config(tmp_path, **over):
    config = cfg.Config(data_dir=tmp_path)
    config.acceptance_fix_max_attempts = 1
    config.acceptance_strict = False
    for k, v in over.items():
        setattr(config, k, v)
    return config


class Agent:
    """Faux run_agent : réponses scriptées (verdict ou correction), mutation d'arbre optionnelle."""

    def __init__(self, replies, tree=None):
        self.replies, self.calls, self.tree = list(replies), [], tree if tree is not None else ["t0"]

    def __call__(self, repo_dir, prompt, model, timeout, log_file, **kw):
        self.calls.append(prompt)
        code, out, mutate = self.replies.pop(0)
        if mutate:
            self.tree[0] = self.tree[0] + "x"
        return code, out


def gate(tmp_path, agent, retest=None, **over):
    config = make_config(tmp_path, **over)
    return acc.run_gate(
        config, "app", tmp_path, [C1, C2], run_agent=agent, snapshot_tree=lambda _d: agent.tree[0],
        base_tree="b0", tests_summary="ok",
        retest=retest or (lambda: ac.AutocorrectOutcome(CmdResult(0, "", ""), 0, ())))


def test_extract_criteria_variants():
    body = "## Description\nD\n\n## Critères d'acceptation\n- [ ] A\n- [x] B\n  suite\n1. C\n\n## Prompt\nP"
    assert extract_acceptance_criteria(body) == ["A", "B suite", "C"]
    assert extract_acceptance_criteria("## Description\nD") == []
    assert extract_acceptance_criteria("## Acceptance criteria\n- X") == ["X"]


def test_prompt_block():
    assert acc.prompt_block(None) == "" and acc.prompt_block([" "]) == ""
    assert "- A" in acc.prompt_block(["A"])


def test_build_verify_prompt_uses_all_exact_task_file_ids():
    criteria = [
        acc.Criterion("spring-01-hello", 1, "GET /api/hello retourne 200"),
        acc.Criterion("spring-01-hello", 2, "Un test MockMvc couvre ce endpoint"),
    ]
    prompt = acc.build_verify_prompt(criteria, "demo-spring", "tests OK", "diff")

    assert '[spring-01-hello.1] GET /api/hello retourne 200' in prompt
    assert '[spring-01-hello.2] Un test MockMvc couvre ce endpoint' in prompt
    assert "chemin RELATIF à cette racine, sans slash initial" in prompt
    assert "N'utilise JAMAIS `/src/...`, `/data/...` ni un chemin absolu" in prompt
    assert "Ne demande pas d'autorisation pour accéder à un répertoire externe" in prompt
    expected_template = json.dumps(
        {
            "criteres": [
                {
                    "id": "spring-01-hello.1",
                    "statut": "REMPLACER_PAR_met_unmet_ou_unverifiable",
                    "preuve": "REMPLACER_PAR_fichier_ligne_ou_constat",
                },
                {
                    "id": "spring-01-hello.2",
                    "statut": "REMPLACER_PAR_met_unmet_ou_unverifiable",
                    "preuve": "REMPLACER_PAR_fichier_ligne_ou_constat",
                },
            ]
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert prompt.rstrip().endswith(acc.MARKER + " " + expected_template)
    assert '"id":"12.1"' not in prompt


def test_criteria_of_numbers_per_issue():
    got = acc.criteria_of([{"row_number": 5, "criteres": ["a", "b"]}, {"row_number": 6}])
    assert [c.cid for c in got] == ["5.1", "5.2"]


def test_criteria_of_supports_string_task_file_ids():
    got = acc.criteria_of([{
        "row_number": "spring-01-hello",
        "criteres": ["GET /api/hello retourne HTTP 200"],
    }])
    assert len(got) == 1
    assert got[0].row == "spring-01-hello"
    assert got[0].cid == "spring-01-hello.1"


def test_report_for_row_supports_string_task_file_ids():
    criterion = acc.Criterion("spring-01-hello", 1, "GET /api/hello retourne HTTP 200")
    outcome = acc.GateOutcome(
        ok=True,
        judgements=[acc.Judgement(criterion, acc.MET, "HelloControllerTest.java:18")],
        attempts=0,
        reason="",
        outcome=None,
    )
    report = acc.report_for_row("spring-01-hello", "demo-spring", outcome)
    assert "Critères d'acceptation validés" in report
    assert "GET /api/hello retourne HTTP 200" in report
    assert "HelloControllerTest.java:18" in report


def test_parse_verdict_ok_and_downgrades():
    out = verdict(("7.1", "met", "src/a.js:4"), ("7.2", "met", ""))
    js = acc.parse_verdict(out, [C1, C2])
    assert [j.status for j in js] == ["met", "unverifiable"]


def test_parse_verdict_fail_closed():
    assert acc.parse_verdict("rien", [C1]) is None
    assert acc.parse_verdict(acc.MARKER + " {pas json", [C1]) is None
    assert acc.parse_verdict(verdict(("7.1", "met", "preuve ok")), [C1, C2]) is None  # critère manquant
    assert acc.parse_verdict(verdict(("7.1", "peut-etre", "x")), [C1]) is None


def test_gate_all_met(tmp_path):
    agent = Agent([(0, verdict(("7.1", "met", "a.js:1"), ("7.2", "met", "t.js:9")), False)])
    out = gate(tmp_path, agent)
    assert out.ok and out.attempts == 0 and len(agent.calls) == 1


def test_gate_unverifiable_not_blocking_unless_strict(tmp_path):
    reply = verdict(("7.1", "met", "a.js:1"), ("7.2", "unverifiable", "visuel"))
    assert gate(tmp_path, Agent([(0, reply, False)])).ok
    assert not gate(tmp_path, Agent([(0, reply, False), (0, "fix", False), (0, reply, False)]),
                    acceptance_strict=True).ok


def test_gate_fix_then_met(tmp_path):
    bad = verdict(("7.1", "unmet", "pas désactivé"), ("7.2", "met", "t.js:9"))
    good = verdict(("7.1", "met", "a.js:5"), ("7.2", "met", "t.js:9"))
    retests = []
    agent = Agent([(0, bad, False), (0, "corrigé", True), (0, good, False)])
    out = gate(tmp_path, agent, retest=lambda: retests.append(1) or ac.AutocorrectOutcome(CmdResult(0, "", ""), 0, ()))
    assert out.ok and out.attempts == 1 and retests == [1]
    assert "pas désactivé" in agent.calls[1]


def test_gate_still_unmet_blocks(tmp_path):
    bad = verdict(("7.1", "unmet", "non"), ("7.2", "met", "t.js:9"))
    out = gate(tmp_path, Agent([(0, bad, False), (0, "fix", True), (0, bad, False)]))
    assert not out.ok and "[7.1]" in out.reason


def test_gate_tests_fail_after_fix(tmp_path):
    bad = verdict(("7.1", "unmet", "non"), ("7.2", "met", "t.js:9"))
    out = gate(tmp_path, Agent([(0, bad, False), (0, "fix", True)]),
               retest=lambda: ac.AutocorrectOutcome(CmdResult(1, "", "boom"), 0, ()))
    assert not out.ok and "tests échouent" in out.reason


def test_gate_no_fix_attempts_allowed(tmp_path):
    bad = verdict(("7.1", "unmet", "non"), ("7.2", "met", "t.js:9"))
    agent = Agent([(0, bad, False)])
    out = gate(tmp_path, agent, acceptance_fix_max_attempts=0)
    assert not out.ok and len(agent.calls) == 1


def test_gate_verifier_modifies_repo_is_refused(tmp_path):
    good = verdict(("7.1", "met", "a.js:5"), ("7.2", "met", "t.js:9"))
    out = gate(tmp_path, Agent([(0, good, True)]))
    assert not out.ok and "lecture seule" in out.reason


def test_gate_unreadable_verdict_retries_then_fails_closed(tmp_path):
    agent = Agent([(0, "pas de verdict", False), (0, "toujours pas", False)])
    out = gate(tmp_path, agent)
    assert not out.ok and len(agent.calls) == 2 and "échec fermé" in out.reason


def test_gate_agent_error_then_success(tmp_path):
    good = verdict(("7.1", "met", "a.js:5"), ("7.2", "met", "t.js:9"))
    assert gate(tmp_path, Agent([(1, "", False), (0, good, False)])).ok


def test_report_markdown(tmp_path):
    out = gate(tmp_path, Agent([(0, verdict(("7.1", "met", "a|b"), ("7.2", "unverifiable", "visuel")), False)]))
    text = acc.report_for_row(7, "app", out)
    assert "validés" in text and "a\\|b" in text and "unverifiable" in text
    assert acc.report_for_row(99, "app", out).count("|") == 0


def test_config_defaults_and_env(monkeypatch):
    monkeypatch.delenv("ACCEPTANCE_ENABLED", raising=False)
    monkeypatch.delenv("ACCEPTANCE_MODEL", raising=False)
    monkeypatch.setenv("MODEL_DEV", "m/dev")
    c = cfg.Config()
    assert c.acceptance_enabled and c.acceptance_fix_max_attempts == 1 and not c.acceptance_strict
    assert c.model_acceptance == "m/dev" and c.acceptance_timeout_sec == 600
    monkeypatch.setenv("ACCEPTANCE_ENABLED", "false")
    monkeypatch.setenv("ACCEPTANCE_MODEL", "m/x")
    c = cfg.Config()
    assert not c.acceptance_enabled and c.model_acceptance == "m/x"
