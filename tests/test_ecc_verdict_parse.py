"""Lecture du verdict ECC : tolérante au Markdown, jamais dupe de la consigne recopiée,
échec fermé sur contradiction (lot 82 — un FAIL explicite, où qu'il soit, rend le verdict FAIL)."""
from __future__ import annotations

from opencode_pipeline.ecc import _parse_verdict


def test_markdown_bold_with_comment():
    assert _parse_verdict("**VERDICT: FAIL** (Due to critical dependency vulnerabilities)") == "FAIL"


def test_plain_backticks_heading():
    assert _parse_verdict("VERDICT: FAIL") == "FAIL"
    assert _parse_verdict("`VERDICT: PASS`") == "PASS"
    assert _parse_verdict("## VERDICT: PASS") == "PASS"
    assert _parse_verdict("verdict : pass.") == "PASS"
    assert _parse_verdict("VERDICT: PASS - aucun problème critique") == "PASS"


def test_contradiction_est_echec_ferme():
    # Lot 82 (audit IA-08) : FAIL et PASS dans la même sortie = verdict FAIL,
    # quel que soit l'ordre — une sortie contradictoire ne débloque rien.
    assert _parse_verdict("VERDICT: FAIL\ntexte\n**VERDICT: PASS**") == "FAIL"
    assert _parse_verdict("**VERDICT: PASS**\ntexte\nVERDICT: FAIL") == "FAIL"


def test_echoed_instruction_is_not_a_verdict():
    assert _parse_verdict("`VERDICT: PASS` (aucun problème) ou `VERDICT: FAIL` (au moins un)") is None
    assert _parse_verdict("VERDICT: PASS ou VERDICT: FAIL") is None


def test_mid_sentence_is_not_a_verdict():
    assert _parse_verdict("Je conclus VERDICT: FAIL parce que") is None
    assert _parse_verdict("pas de verdict ici") is None
