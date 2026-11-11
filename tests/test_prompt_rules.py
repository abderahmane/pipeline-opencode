"""La consigne « chemins RELATIFS » est présente dans chaque prompt IA du pipeline."""
from __future__ import annotations

from opencode_pipeline import acceptance as acc
from opencode_pipeline import design_review, ecc, review_fix, security_scan
from opencode_pipeline.design_review import REVIEWERS
from opencode_pipeline.ecc import EccOutcome
from opencode_pipeline.prompt_rules import PATH_RULE


def test_rule_text_is_explicit():
    assert "RACINE du dépôt" in PATH_RULE and "RELATIF" in PATH_RULE
    assert "JAMAIS" in PATH_RULE and "/src/" in PATH_RULE and "autorisation" in PATH_RULE


def _shared_rule_prompts() -> dict[str, str]:
    criterion = acc.Criterion("t-01", 1, "texte")
    finding = security_scan.Finding("semgrep", "r", "ERROR", "a.py", 3, "msg")
    return {
        "acceptance-fix": acc.build_fix_prompt([acc.Judgement(criterion, acc.UNMET, "e")]),
        "review-fix": review_fix.build_fix_prompt(
            EccOutcome(review_fail_text="X", blocked="b", blocked_by_fail=True)),
        "security-fix": security_scan.build_fix_prompt([finding]),
        "ecc-review": ecc.REVIEW_PROMPT,
        "ecc-security": ecc.SECURITY_PROMPT,
    }


def test_fix_and_ecc_prompts_carry_the_shared_path_rule():
    missing = [name for name, text in _shared_rule_prompts().items() if PATH_RULE not in text]
    assert not missing, missing


def test_design_and_acceptance_verify_prompts_forbid_absolute_paths():
    reviewer = next(iter(REVIEWERS))
    prompts = {
        "design": design_review.build_design_prompt("repo", "tâche"),
        "review": design_review.build_review_prompt(reviewer, "repo", "tâche", "plan"),
        "revise": design_review.build_revise_prompt(
            "repo", "tâche", "plan", [(reviewer, design_review.Finding("eleve", "x"))]),
        "acceptance-verify": acc.build_verify_prompt([acc.Criterion("t-01", 1, "x")], "repo", "ok", "diff"),
    }
    for name, text in prompts.items():
        low = text.lower()
        assert "relatif" in low and "slash initial" in low, name
