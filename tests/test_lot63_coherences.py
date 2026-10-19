"""Lot 63 — cohérences de l'exemple livré (deux engagements verrouillés).

1. La règle « Tests » d'agent_rules.md cite TOUTES les familles que le garde
   « tests désactivés » détecte (_SKIP_MARKERS, 12 familles) : l'IA ne doit
   être surprise par aucune désactivation bloquée ou signalée — la guidance
   ne doit pas être en retard sur la détection (audit post-lot 62, note 1 :
   fixme, skipUnless, t.Skipf et QUnit.skip manquaient à la liste).
2. MODEL_BRANCHE de .env.example est aligné sur un modèle opencode/* (même
   valeur que MODEL_DEV) : l'exemple livré n'expose plus un modèle d'un autre
   provider dans le bloc « Modèles IA du pipeline » (décision opérateur).

Aucun comportement du code ne change : les DÉFAUTS de config.py restent
`glm-flash/glm-5.3-flash` (la table du README les documente) et MODEL_BRANCHE
reste ignoré par le nommage local du pipeline.
"""
from __future__ import annotations

from pathlib import Path

from opencode_pipeline.autocorrect_guard import _SKIP_MARKERS

RACINE = Path(__file__).resolve().parent.parent
REGLES = (RACINE / "opencode_pipeline" / "agent_rules.md").read_text("utf-8")
EXEMPLE = (RACINE / ".env.example").read_text("utf-8")


def _valeur_exemple(cle: str) -> str:
    """Valeur active (non commentée) d'une clé du .env.example, sinon échec."""
    for ligne in EXEMPLE.splitlines():
        s = ligne.strip()
        if s.startswith(cle + "="):
            return s[len(cle) + 1 :]
    raise AssertionError(f"{cle} absente de .env.example")


# ---------------------------------------------------------------------------
# 1. agent_rules.md : la guidance rattrape la détection
# ---------------------------------------------------------------------------

def test_agent_rules_cite_un_representant_de_chaque_famille_du_garde():
    # Un représentant textuel PAR famille de _SKIP_MARKERS (12 familles).
    familles = (
        "xit",               # xit/xdescribe (jasmine/jest)
        ".skip",             # it/describe/test.skip
        "only",              # fit/fdescribe/.only
        "@Disabled",         # annotations Java
        "pytest.mark.skip",  # pytest skip/xfail
        "@unittest.skip",    # unittest skip/skipIf/skipUnless
        "skipUnless",        # (lot 63) fin de la famille unittest
        "t.Skip",            # t.Skip/t.Skipf/t.SkipNow (Go)
        "t.Skipf",           # (lot 63) variante formatée Go
        "this.skip",         # mocha
        "todo",              # it/test.describe.todo
        "fixme",             # (lot 63) it/test.describe.fixme
        "@Test(enabled = false)",  # TestNG
        "QUnit.skip",        # (lot 63) QUnit
    )
    manquantes = [f for f in familles if f not in REGLES]
    assert not manquantes, f"familles absentes d'agent_rules.md : {manquantes}"


def test_agent_rules_skip_markers_couvrent_les_12_familles_du_garde():
    # Garde structurel : le garde du code reste à 12 familles ; si un futur lot
    # en ajoute une 13e, ce test rappelle de compléter agent_rules.md.
    # Lot 72 : 3 familles ajoutées (assumeTrue(false)/assumeFalse(true), .skipIf,
    # .skip.each) et agent_rules.md complété en conséquence → 15.
    assert len(_SKIP_MARKERS) == 15
    # RSpec « skip » (ancre début de ligne) : représenté par le token `skip`
    # de la liste, maven par sa ligne dédiée.
    assert "`skip`" in REGLES or "`skip`," in REGLES
    assert "maven.test.skip" in REGLES and "skipTests" in REGLES
    # Lot 72 : chaque nouvelle famille est citée à l'IA (guidance = détection).
    assert "assumeTrue(false)" in REGLES and "assumeFalse(true)" in REGLES
    assert ".skipIf" in REGLES and ".skip.each" in REGLES


def test_agent_rules_regles_lot61_toujours_intactes():
    # Non-régression F8 (lot 61) : la règle ne pousse plus l'IA à modifier
    # un test existant, et les instantanés restent cités.
    assert "mets à jour les tests" not in REGLES
    assert "Ne modifie JAMAIS un test existant" in REGLES
    assert "__snapshots__" in REGLES
    assert "*.snap" in REGLES


# ---------------------------------------------------------------------------
# 2. .env.example : MODEL_BRANCHE aligné sur opencode (décision opérateur)
# ---------------------------------------------------------------------------

def test_model_branche_exemple_aligne_sur_modele_general():
    DEEPSEEK = "opencode/deepseek-v4.1-flash-free"
    assert _valeur_exemple("MODEL_BRANCHE") == DEEPSEEK
    # Cohérence du bloc : la branche reprend le modèle général (MODEL_DEV).
    assert _valeur_exemple("MODEL_DEV") == DEEPSEEK
    # Plus aucun modèle d'un autre provider dans le bloc « Modèles IA » :
    # seuls MODEL_FIX/ECC_MODEL_REVIEW/ECC_MODEL_COMMIT_MESSAGE restent sur
    # l'autre modèle opencode (choix lot 62).
    assert _valeur_exemple("MODEL_FIX") == "opencode/glm-5.3-flash-free"


def test_defauts_code_inchanges_model_branche_et_modeles():
    # Le lot 63 change l'EXEMPLE, jamais le comportement par défaut.
    # Lot 82 (audit CFG-05) : MODEL_FIX hérite de la valeur effective de
    # MODEL_DEV — la forme exacte de l'héritage est verrouillée ici.
    config_py = (RACINE / "opencode_pipeline" / "config.py").read_text("utf-8")
    assert 'os.environ.get("MODEL_BRANCHE", "glm-flash/glm-5.3-flash")' in config_py
    assert 'os.environ.get("MODEL_DEV", "glm-flash/glm-5.3-flash")' in config_py
    assert ('os.environ.get("MODEL_FIX")\n        or os.environ.get("MODEL_DEV")\n'
            '        or "glm-flash/glm-5.3-flash"') in config_py


def test_exemple_gardes_lot62_toujours_en_place():
    # Les 7 valeurs du lot 62 restent exactes (non-régression).
    DEEPSEEK = "opencode/deepseek-v4.1-flash-free"
    GLM = "opencode/glm-5.3-flash-free"
    attendues = {
        "MODEL_DEV": DEEPSEEK,
        "MODEL_FIX": GLM,
        "ECC_MODEL": DEEPSEEK,
        "ECC_MODEL_SECURITY": DEEPSEEK,
        "ECC_MODEL_REVIEW": GLM,
        "ECC_MODEL_COMMIT_MESSAGE": GLM,
        "ECC_MODEL_BUILD_FIX": DEEPSEEK,
    }
    for cle, valeur in attendues.items():
        assert _valeur_exemple(cle) == valeur, cle
    # Toutes les valeurs de modèles de l'exemple sont non vides.
    for ligne in EXEMPLE.splitlines():
        s = ligne.strip()
        if s.startswith(("MODEL_", "ECC_MODEL")) and "=" in s:
            cle, valeur = s.split("=", 1)
            assert valeur, f"{cle} vide dans .env.example"


def test_sonde_opencode_ne_change_pas_avec_model_branche():
    # La sonde « Version d'opencode » collecte {model_dev, model_fix,
    # model_branche} ∪ {ecc_*} : deepseek étant déjà couvert par MODEL_DEV,
    # l'alignement de MODEL_BRANCHE n'ajoute aucun modèle à sonder.
    import inspect

    from opencode_pipeline import startup_check

    source = inspect.getsource(startup_check)
    assert "config.model_branche" in source  # le modèle reste collecté
