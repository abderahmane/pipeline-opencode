"""Correction automatique bornée après un VERDICT: FAIL d'une revue ECC."""
from __future__ import annotations

from opencode_pipeline import budgets, review_fix
from opencode_pipeline.ecc import EccOutcome


def _outcome():
    return EccOutcome(blocked="la revue de sécurité ECC a rendu VERDICT: FAIL", blocked_by_fail=True,
                      security_fail_text="Injection SQL ligne 12", review_fail_text="Régression sur /ping")


def test_prompt_contains_both_reports_and_the_guardrails():
    prompt = review_fix.build_fix_prompt(_outcome())
    assert "Injection SQL ligne 12" in prompt and "Régression sur /ping" in prompt
    assert "DONNÉES" in prompt and "nosem" in prompt and "Ne modifie jamais un test existant" in prompt


def test_prompt_only_mentions_the_review_that_failed():
    prompt = review_fix.build_fix_prompt(EccOutcome(security_fail_text="X", blocked="b", blocked_by_fail=True))
    assert "REVUE DE SÉCURITÉ" in prompt and "RELECTURE DE CODE" not in prompt


def test_apply_fix_runs_the_agent_once(config, tmp_path):
    calls = []

    def agent(repo_dir, prompt, model, timeout, log_file, **kw):
        calls.append((prompt, model))
        return 0, "ok"

    assert review_fix.apply_fix(config, "app", tmp_path, _outcome(), run_agent=agent, task_budgets=None, attempt=1) == (True, "")
    assert len(calls) == 1 and calls[0][1] == config.model_fix


def test_apply_fix_reports_an_agent_failure(config, tmp_path):
    ok, why = review_fix.apply_fix(config, "app", tmp_path, _outcome(), run_agent=lambda *a, **k: (1, "boom"),
                                   task_budgets=None, attempt=1)
    assert not ok and "code 1" in why


def test_apply_fix_refuses_when_the_task_budget_is_spent(config, tmp_path):
    budget = budgets.TaskBudget(row=1, total_sec=0.0)
    ok, why = review_fix.apply_fix(config, "app", tmp_path, _outcome(), run_agent=lambda *a, **k: (0, "ok"),
                                   task_budgets=[budget], attempt=1)
    assert not ok and "budget" in why
