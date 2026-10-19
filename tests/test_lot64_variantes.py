"""Lot 64 — variantes de familles citées dans agent_rules.md.

L'audit post-lot 63 (46 OK / 1 écart / 2 notes) a relevé que la règle
« Tests » d'agent_rules.md cite les FAMILLES détectées par le garde « tests
désactivés » (_SKIP_MARKERS) mais pas TOUTES leurs VARIANTES :

- `@Ignore` — le garde compile `@(?:Disabled|Ignore)\\b` mais la guidance
  ne nommait que `@Disabled` ;
- `pytest.mark.skipif`, `pytest.mark.xfail` et la forme d'appel
  `pytest.skip(` — le garde compile
  `pytest\\.mark\\.(?:skip|skipif|xfail)\\b|pytest\\.skip\\s*\\(` mais la
  guidance ne nommait que `pytest.mark.skip`.

Le lot 64 complète la liste (la guidance rattrape la détection, même
granularité que le lot 63) : l'IA ne peut plus être surprise par une forme
quasiment identique déjà bloquée. Aucun changement de code ni de détection :
le garde reste à 12 familles, ses regex et les règles du lot 61 sont
inchangés.
"""
from __future__ import annotations

from pathlib import Path

from opencode_pipeline.autocorrect_guard import _SKIP_MARKERS, skip_marker_detail

RACINE = Path(__file__).resolve().parent.parent
REGLES = (RACINE / "opencode_pipeline" / "agent_rules.md").read_text("utf-8")

# ---------------------------------------------------------------------------
# 1. La guidance cite TOUTES les variantes que le garde détecte
# ---------------------------------------------------------------------------


def test_agent_rules_cite_toutes_les_variantes_du_garde():
    # Formes détectées par les regex du garde mais absentes de la liste
    # avant le lot 64 (audit : « variantes de familles non citées »).
    variantes = (
        "@Ignore",              # famille @Disabled/@Ignore (JUnit 4)
        "pytest.mark.skipif",   # famille pytest skip/xfail
        "pytest.mark.xfail",    # famille pytest skip/xfail
        "pytest.skip",          # forme d'appel direct pytest.skip(...)
    )
    absentes = [v for v in variantes if v not in REGLES]
    assert not absentes, f"variantes absentes d'agent_rules.md : {absentes}"


def test_garde_detecte_effectivement_les_variantes_citees():
    # Le lien guidance <-> détection reste réel : chaque forme citée
    # déclenche bien la famille correspondante de skip_marker_detail.
    exemples = (
        ("pytest skip/xfail", "import pytest\npytest.mark.xfail('raison')\n"),
        ("pytest skip/xfail", "import pytest\npytest.mark.skipif(VRAI, reason='r')\n"),
        ("pytest skip/xfail", "import pytest\npytest.skip('raison')\n"),
        ("@Disabled/@Ignore", "@Ignore\nclass T {};\n"),
    )
    for label, texte in exemples:
        detail = skip_marker_detail("", texte)
        assert detail is not None, f"aucune détection pour {label} : {texte!r}"
        assert label in detail, f"{texte!r} -> {detail!r} (attendu {label})"


# ---------------------------------------------------------------------------
# 2. Non-régression : la détection et les règles antérieures sont intactes
# ---------------------------------------------------------------------------


def test_compte_familles_inchange_et_tokens_lots_precedents():
    # Le lot 64 ne touchait PAS la détection : 12 familles à son époque. Le
    # lot 72 en ajoute 3 (assumeTrue(false)/assumeFalse(true), .skipIf,
    # .skip.each) et passe le comptage SANS les commentaires — total 15.
    assert len(_SKIP_MARKERS) == 15
    for token in (
        "fixme", "skipUnless", "t.Skipf", "QUnit.skip",          # lot 63
        "@Disabled", "pytest.mark.skip",                          # familles
        "@unittest.skip", "t.Skip", "this.skip",                  # lot 61
        "@Test(enabled = false)",
        "Ne modifie JAMAIS un test existant",                     # règle F8 lot 61
        "__snapshots__", "*.snap",
    ):
        assert token in REGLES, f"token perdu d'agent_rules.md : {token}"
