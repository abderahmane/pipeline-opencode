"""Tests du lot 60 — mode « additions » de la barrière de publication.

PUBLISH_TEST_CHANGE_MODE=additions (défaut) : dans un fichier de test EXISTANT,
les ajouts purs (aucune ligne existante retirée, réordonnée ou modifiée) sont
signalés sans blocage ; toute modification/suppression d'une ligne existante
reste bloquée, comme les configs de test, la CI et les scripts de validation
(quel que soit le statut), les marqueurs de skip/only ajoutés, et les fichiers
touchés par l'IA de correction. Valeur inconnue → repli « block » (échec fermé)
; posture production : « additions » = avertissement simple, « allow » = refus.

Vrais dépôts git locaux (esprit du lot 40) : ce sont les contenus avant/après
RÉELS du diff indexé qui sont analysés, pas des entrées fabriquées — et le
défaut de la Config est vérifié sans aucune variable d'environnement.
"""
from __future__ import annotations

import subprocess

import pytest

from opencode_pipeline import publish_gate
from opencode_pipeline.autocorrect_guard import ChangedTestFile, snapshot_tree
from opencode_pipeline.config import Config
from opencode_pipeline.config_check import (
    check_profile_enforcement,
    check_publication_policy,
    security_protections,
)
from opencode_pipeline.publish_gate import (
    CAT_TEST,
    CAT_TEST_CONFIG,
    DiffEntry,
    _pure_additions,
    evaluate_policy,
    evaluate_publication,
)

PROXY = {"HTTPS_PROXY": "http://egress-proxy:3128"}


# ---------------------------------------------------------------------------
# Outillage git (mêmes helpers que le lot 40 : vrais dépôts, staging réel)
# ---------------------------------------------------------------------------

def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _write(root, files):
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _init_repo(path, files):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _write(path, files)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _stage(root):
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)


def _config(tmp_path, *, mode=None):
    (tmp_path / "data").mkdir(exist_ok=True)
    cfg = Config(
        repos=[],
        data_dir=tmp_path / "data",
        gitlab_token="fake", telegram_bot_token="fake", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=False,
    )
    if mode is not None:
        cfg.publish_test_change_mode = mode
    return cfg


def _publish(repo, tmp_path, baseline, *, mode=None, **kwargs):
    return evaluate_publication(
        _config(tmp_path, mode=mode), repo, "repo-demo", "feat_x", baseline,
        policy_active=True, tests_ok=True, **kwargs,
    )


FICHIER_TEST = "def test_ping():\n    assert ping() == 'pong'\n"
FICHIER_TEST_AUGMENTE = FICHIER_TEST + "\n\ndef test_pong():\n    assert ping() == 'pong'\n"


# ---------------------------------------------------------------------------
# _pure_additions : sous-séquence ligne à ligne (pur, sans git)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("old,new", [
    ("a\nb\n", "a\nX\nb\n"),                       # insertion au milieu
    ("a\nb\n", "a\nb\nc\n"),                       # ajout à la fin
    ("a\nb", "a\nb\nc\n"),                         # fichier sans \n final augmenté
    ("", "def test_x():\n    assert True\n"),      # fichier vide → contenu
    ("a\nb\n", "a\nb\na\nb\n"),                    # duplication de lignes existantes
    ("\n", "a\n\n"),                               # ligne vide conservée + ajout
])
def test_ajouts_purs_insertions_seules(old, new):
    assert _pure_additions(old, new) is True


@pytest.mark.parametrize("old,new", [
    ("a\nb\n", "a\nB\n"),                          # ligne modifiée
    ("a\nb\n", "a\n"),                             # ligne supprimée
    ("a\nb\n", "b\na\n"),                          # lignes réordonnées
    ("a\nb\n", "a\nb"),                            # \n final retiré (choix conservateur)
    ("a\nb\n", ""),                                # fichier vidé
    ("a\nb\n", "b\na\nc\n"),                       # réordonnancement sous un ajout
])
def test_ajouts_non_purs_modification_suppression_reordonnancement(old, new):
    assert _pure_additions(old, new) is False


def test_contenu_trop_volumineux_echec_ferme(monkeypatch):
    """Contenu tronqué (_MAX_DETAIL_BYTES atteint) : analyse incertaine → False."""
    monkeypatch.setattr(publish_gate, "_MAX_DETAIL_BYTES", 8)
    assert _pure_additions("x" * 20, "x" * 20 + "y\n") is False


# ---------------------------------------------------------------------------
# evaluate_policy : la branche « mode additions »
# ---------------------------------------------------------------------------

def test_mode_additions_signale_les_ajouts_purs_dans_un_test_existant():
    decision = evaluate_policy(
        [DiffEntry("M", "tests/test_api.py", category=CAT_TEST, additions_only=True)],
        mode="additions", allowed_paths=[],
    )
    assert not decision.blocked
    assert decision.files[0].action == "signale"
    assert decision.files[0].exception == "mode additions (ajouts purs)"
    assert decision.exceptions_used == ("tests/test_api.py → mode additions (ajouts purs)",)


def test_mode_additions_bloque_la_modification_d_un_test_existant():
    decision = evaluate_policy(
        [DiffEntry("M", "tests/test_api.py", category=CAT_TEST, additions_only=False)],
        mode="additions", allowed_paths=[],
    )
    assert decision.blocked and "tests/test_api.py" in decision.reasons[0]
    assert decision.exceptions_used == ()


def test_mode_additions_bloque_les_marqueurs_de_skip_meme_en_ajout_pur():
    decision = evaluate_policy(
        [DiffEntry("M", "tests/test_api.py", category=CAT_TEST, additions_only=True,
                   detail="test(s) désactivé(s) ajouté(s) : .skip ×1")],
        mode="additions", allowed_paths=[],
    )
    assert decision.blocked and ".skip" in decision.reasons[0]


def test_mode_block_reste_strict_meme_pour_des_ajouts_purs():
    """Opt-out strict (comportement lot 40) : les ajouts purs eux-mêmes bloquent."""
    decision = evaluate_policy(
        [DiffEntry("M", "tests/test_api.py", category=CAT_TEST, additions_only=True)],
        mode="block", allowed_paths=[],
    )
    assert decision.blocked and decision.exceptions_used == ()


def test_mode_additions_ne_touche_pas_aux_autres_categories():
    decision = evaluate_policy([
        DiffEntry("M", "pytest.ini", category=CAT_TEST_CONFIG, additions_only=True),
        DiffEntry("D", "tests/test_old.py", category=CAT_TEST),
        DiffEntry("A", "tests/test_new.py", category=CAT_TEST),
        DiffEntry("M", "tests/test_other.py", category=CAT_TEST, additions_only=True,
                  detail="test(s) désactivé(s) ajouté(s) : xfail ×1"),
    ], mode="additions", allowed_paths=[])
    by_path = {f.path: f for f in decision.files}
    assert by_path["pytest.ini"].action == "bloque"        # config de test : tout statut
    assert by_path["tests/test_old.py"].action == "bloque"  # suppression : jamais « ajout pur »
    assert by_path["tests/test_new.py"].action == "signale"  # nouveau fichier propre : inchangé
    assert by_path["tests/test_other.py"].action == "bloque"  # marqueur ajouté : bloque
    assert decision.blocked


def test_mode_allow_conserve_son_exception_historique():
    """En mode allow, l'exception reste « mode allow » — pas la branche additions."""
    decision = evaluate_policy(
        [DiffEntry("M", "tests/test_api.py", category=CAT_TEST, additions_only=True)],
        mode="allow", allowed_paths=[],
    )
    assert not decision.blocked
    assert decision.files[0].exception == "mode allow"


# ---------------------------------------------------------------------------
# Intégration : vrais dépôts git, config par DÉFAUT (= additions)
# ---------------------------------------------------------------------------

def test_ajouter_un_test_a_la_fin_d_un_fichier_existant_est_signale(tmp_path):
    """Le cas visé par le lot : la tâche ajoute un 4e test sans toucher aux 3
    autres — signalé, pas bloqué, exception tracée dans le rapport."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "def ping():\n    return 'pong'\n",
                                          "tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": FICHIER_TEST_AUGMENTE})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert not pub.blocked
    assert pub.report["decision"] == "publie"
    assert pub.report["mode"] == "additions"
    assert pub.report["controles"]["politique"] == "mode additions"
    fichier = [f for f in pub.report["fichiers"] if f["path"] == "tests/test_app.py"][0]
    assert fichier["action"] == "signale" and fichier["exception"] == "mode additions (ajouts purs)"
    assert "tests/test_app.py → mode additions (ajouts purs)" in pub.report["exceptions_utilisees"]


def test_affaiblir_une_assertion_reste_bloque_par_defaut(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": "def test_ping():\n    assert True\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)   # config par défaut : additions
    assert pub.blocked and any("tests/test_app.py" in r for r in pub.reasons)


def test_supprimer_une_ligne_bloque(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": "def test_ping():\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked


def test_reordonner_des_lignes_bloque(tmp_path):
    """Réordonner n'est pas un ajout : l'ordre des assertions fait partie du test
    (les lignes existantes ne se retrouvent plus dans le même ordre)."""
    repo = _init_repo(tmp_path / "repo", {
        "tests/test_app.py": "def test_ping():\n    assert a == 1\n    assert b == 2\n"})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": "def test_ping():\n    assert b == 2\n    assert a == 1\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked


def test_inserer_une_ligne_au_milieu_est_ajout_pur_risque_residuel(tmp_path):
    """Risque résiduel DOCUMENTÉ du mode additions : insérer une ligne (return
    précoce, mock de module...) dans le corps d'un test existant est un « ajout
    pur » — signalé, pas bloqué. C'est le compromis assumé, affiché par
    --check-config et la posture production."""
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": "def test_ping():\n    return\n    assert ping() == 'pong'\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert not pub.blocked
    fichier = [f for f in pub.report["fichiers"] if f["path"] == "tests/test_app.py"][0]
    assert fichier["action"] == "signale" and "ajouts purs" in fichier["exception"]


def test_ajouter_un_marqueur_skip_bloque_meme_en_ajout_pur(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py":
                  FICHIER_TEST + "\n\ndef test_desactive():\n    pytest.skip('plus tard')\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked and any("skip" in r.lower() for r in pub.reasons)


def test_ajout_sans_retour_a_la_ligne_final_est_ajout_pur(tmp_path):
    """Fichier sans « \\n » final augmenté : contenu avant = sous-séquence → signalé."""
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST.rstrip("\n")})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": FICHIER_TEST_AUGMENTE})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert not pub.blocked
    fichier = [f for f in pub.report["fichiers"] if f["path"] == "tests/test_app.py"][0]
    assert fichier["action"] == "signale" and "ajouts purs" in fichier["exception"]


def test_mode_block_explicite_reste_bloquant_sur_ajouts_purs(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": FICHIER_TEST_AUGMENTE})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline, mode="block")
    assert pub.blocked and any("tests/test_app.py" in r for r in pub.reasons)


def test_mode_inconnu_replie_sur_block_meme_pour_des_ajouts_purs(tmp_path):
    """Valeur inconnue : repli « block » (échec fermé) — une typo ne relâche rien."""
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": FICHIER_TEST_AUGMENTE})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline, mode="addition")   # typo volontaire
    assert pub.blocked


def test_la_correction_ia_qui_touche_un_test_bloque_meme_en_additions(tmp_path):
    """L'entité qui répare ne touche pas à ce qui valide : même un ajout pur fait
    par l'IA de correction bloque (détection autocorrect_guard)."""
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": FICHIER_TEST})
    baseline = snapshot_tree(repo)
    _write(repo, {"tests/test_app.py": FICHIER_TEST_AUGMENTE})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline,
                   modified_tests=(ChangedTestFile("M", "tests/test_app.py"),))
    assert pub.blocked
    assert any("tests/test_app.py" in r and "IA de correction" in r for r in pub.reasons)


# ---------------------------------------------------------------------------
# Défaut de la Config et normalisation (hors env, hermétique)
# ---------------------------------------------------------------------------

def test_le_defaut_est_additions(monkeypatch):
    monkeypatch.delenv("PUBLISH_TEST_CHANGE_MODE", raising=False)
    assert Config().publish_test_change_mode == "additions"


@pytest.mark.parametrize("brut,attendu", [
    ("block", "block"), ("allow", "allow"), ("additions", "additions"),
    ("  BLOCK  ", "block"), ("Additions", "additions"), ("ALLOW", "allow"),
])
def test_valeurs_explicites_normalisees(monkeypatch, brut, attendu):
    monkeypatch.setenv("PUBLISH_TEST_CHANGE_MODE", brut)
    assert Config().publish_test_change_mode == attendu


# ---------------------------------------------------------------------------
# --check-config et posture production
# ---------------------------------------------------------------------------

def test_la_politique_documente_le_defaut_additions(config):
    result = check_publication_policy(config)   # fixture conftest : défaut additions
    assert result.ok and "additions (défaut)" in result.detail and "ajouts purs" in result.detail


def _rendre_production(config):
    config.security_profile = "production"
    config.allowed_authors = ["alice"]
    config.issue_provenance_check = True
    config.secret_scan_enabled = True
    config.secret_scan_blocking = True
    config.egress_proxy_required = True
    config.ecc_enabled = True
    config.ecc_agentshield_enabled = True
    config.ecc_agentshield_blocking = True
    config.publish_integrity_check = True
    config.publish_test_change_mode = "additions"
    config.allow_unprotected_proc = False
    return config


def test_profil_production_additions_avertissement_sans_refus(config):
    """Le défaut additions reste publiable en production : avertissement simple
    (non critique), jamais un refus — contrairement à « allow »."""
    results = check_profile_enforcement(_rendre_production(config), environ=PROXY)
    assert not [r for r in results if not r.ok and r.critical]
    avertissement = [r for r in results if not r.ok and not r.critical
                     and "mode additions" in r.label]
    assert avertissement and "Barrière stricte : PUBLISH_TEST_CHANGE_MODE=block" in avertissement[0].detail


def test_profil_production_allow_refuse_toujours(config):
    _rendre_production(config)
    config.publish_test_change_mode = "allow"
    refus = [r for r in check_profile_enforcement(config, environ=PROXY) if not r.ok and r.critical]
    assert any("tests publiables" in r.label for r in refus)


def test_protection_publie_active_en_additions_inactive_en_allow(config):
    protections = dict((nom, active) for nom, active, _ in security_protections(config))
    publiee = [nom for nom in protections if "publication contrôlée" in nom][0]
    assert protections[publiee] is True          # défaut additions : barrière réelle
    config.publish_test_change_mode = "allow"
    protections = dict((nom, active) for nom, active, _ in security_protections(config))
    assert protections[publiee] is False
