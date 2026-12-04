"""V2-L11A: oracle du chemin séquentiel réel, avant tout parallélisme.

Les résultats IA sont factices. Aucun benchmark ni appel fournisseur.
"""
from __future__ import annotations

import pytest

from opencode_pipeline import ecc

_RESULTS = {
    "pass": (0, "VERDICT: PASS"),
    "fail": (0, "VERDICT: FAIL"),
    "absent": (0, "aucun verdict"),
    "error": (124, "VERDICT: PASS"),
}


def _verdict(result):
    return {"pass": "PASS", "fail": "FAIL"}.get(result)


@pytest.mark.parametrize("security", _RESULTS)
@pytest.mark.parametrize("review", _RESULTS)
@pytest.mark.parametrize("blocking", [False, True])
@pytest.mark.parametrize("fail_closed", [False, True])
def test_sequential_oracle(config, tmp_path, monkeypatch, security, review, blocking, fail_closed):
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_commit_message_enabled = True
    config.ecc_security_review_blocking = blocking
    config.ecc_reviews_fail_closed = fail_closed
    calls = []

    def fake_guard(repo, cfg, logs, prompt, log_name, **kwargs):
        calls.append(log_name)
        if log_name == "commit_msg":
            return ecc._GuardedRun(0, "fix: oracle", False, True)
        code, output = _RESULTS[security if log_name == "security" else review]
        return ecc._GuardedRun(code, output, False, True)

    monkeypatch.setattr(ecc, "_guarded_ai_call", fake_guard)
    outcome = ecc.run_ecc_checks(tmp_path, config, tmp_path / "logs", "fallback")
    assert outcome is not None
    security_block = (security == "fail" and blocking) or (fail_closed and security != "pass")
    review_block = not security_block and fail_closed and review != "pass"
    blocked = security_block or review_block
    explicit_failure = (security_block and security == "fail") or (review_block and review == "fail")
    expected_calls = ["security"]
    if not security_block:
        expected_calls.append("review")
    if not blocked:
        expected_calls.append("commit_msg")
    assert calls == expected_calls
    assert outcome.security_done is True
    assert outcome.review_done is (not security_block)
    assert outcome.security_verdict == _verdict(security)
    assert outcome.review_verdict == (None if security_block else _verdict(review))
    assert outcome.security_fail_text == ("VERDICT: FAIL" if security == "fail" else "")
    assert outcome.review_fail_text == ("VERDICT: FAIL" if not security_block and review == "fail" else "")
    assert bool(outcome.blocked) is blocked
    assert outcome.blocked_by_fail is explicit_failure
    assert outcome.fixable is explicit_failure
    assert outcome.tree_clean is True
    assert outcome.commit_message == (None if blocked else "fix: oracle")
    assert len(outcome.notes) == (1 if security_block else 2)
    assert "Revue de sécurité ECC" in outcome.notes[0]
    if not security_block:
        assert "Relecture ECC" in outcome.notes[1]
    if blocked:
        reason = {
            "fail": "a rendu VERDICT: FAIL",
            "absent": "n'a fourni aucun verdict exploitable",
            "error": "n'a pas abouti (mode fail-closed)",
        }
        phase = "la revue de sécurité ECC" if security_block else "la relecture ECC"
        assert outcome.blocked == f"{phase} {reason[security if security_block else review]}"


@pytest.mark.parametrize("fail_closed", [False, True])
@pytest.mark.parametrize("phase", ["security", "review"])
def test_snapshot_unavailable(config, tmp_path, monkeypatch, fail_closed, phase):
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_commit_message_enabled = False
    config.ecc_reviews_fail_closed = fail_closed
    calls = []

    def fake_guard(repo, cfg, logs, prompt, log_name, **kwargs):
        calls.append(log_name)
        if log_name == phase:
            return None
        return ecc._GuardedRun(0, "VERDICT: PASS", False, True)

    monkeypatch.setattr(ecc, "_guarded_ai_call", fake_guard)
    outcome = ecc.run_ecc_checks(tmp_path, config, tmp_path / "logs", "fallback")
    assert outcome is not None
    assert bool(outcome.blocked) is fail_closed
    assert outcome.fixable is False
    assert calls == (["security"] if phase == "security" and fail_closed else ["security", "review"])
    assert getattr(outcome, f"{phase}_done") is False
    assert getattr(outcome, f"{phase}_verdict") is None


@pytest.mark.parametrize("phase", ["security", "review"])
@pytest.mark.parametrize("restored", [False, True])
def test_sequential_mutation_contract(config, tmp_path, monkeypatch, phase, restored):
    """Historique: une restauration réussie laisse le verdict exploitable.

    Le futur mode parallèle doit invalider les deux verdicts même dans ce cas.
    """
    config.ecc_enabled = True
    config.ecc_security_review_enabled = True
    config.ecc_code_review_enabled = True
    config.ecc_commit_message_enabled = True
    config.ecc_reviews_fail_closed = True
    calls = []

    def fake_guard(repo, cfg, logs, prompt, log_name, **kwargs):
        calls.append(log_name)
        if log_name == "commit_msg":
            return ecc._GuardedRun(0, "fix: oracle", False, True)
        return ecc._GuardedRun(0, "VERDICT: PASS", log_name == phase, log_name != phase or restored)

    monkeypatch.setattr(ecc, "_guarded_ai_call", fake_guard)
    outcome = ecc.run_ecc_checks(tmp_path, config, tmp_path / "logs", "fallback")
    assert outcome is not None
    assert outcome.tree_clean is restored
    assert getattr(outcome, f"{phase}_verdict") == "PASS"
    assert any("modifié des fichiers" in note for note in outcome.notes)
    assert ("commit_msg" in calls) is restored
    assert (outcome.commit_message is not None) is restored
