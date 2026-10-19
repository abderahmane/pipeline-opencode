"""Lot 65 — cloudbuild.json classé CI dans la barrière de publication.

Les audits post-lot 63/64 ont relevé la même NOTE résiduelle : la regex des
workflows CI (`_CI_PATH_RE` de publish_gate) couvrait `cloudbuild.yaml` et
`cloudbuild.yml` (Google Cloud Build) mais pas `cloudbuild.json`, la variante
JSON officielle équivalente de Google Cloud Build. Un diff touchant
`cloudbuild.json` restait classé « code publié » au lieu de « ci » : même
blocage par défaut dans ce cas précis, mais une catégorie fausse n'est jamais
anodine — « code » est la seule catégorie publie sans détail, l'IA ne voyait
donc aucun signal spécifique à un mécanisme de CI.

Le lot 65 étend la regex à `.json` (et aux variantes suffixées type
`cloudbuild.prod.json`). Aucun autre changement : catégories, défauts
d'action et exceptions inchangés.
"""
from __future__ import annotations

from pathlib import Path

from opencode_pipeline.publish_gate import (
    ACTION_BLOCK,
    ACTION_SIGNAL,
    CAT_CI,
    CAT_SENSITIVE,
    DiffEntry,
    classify_path,
    evaluate_policy,
)

RACINE = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# 1. cloudbuild.json (et variantes) classé CI
# ---------------------------------------------------------------------------


def test_cloudbuild_json_classe_ci():
    # Le cas relevé par les audits : A et M sur cloudbuild.json.
    assert classify_path("cloudbuild.json", "A")[0] == CAT_CI
    assert classify_path("cloudbuild.json", "M")[0] == CAT_CI


def test_variantes_yaml_et_json_classees_ci():
    # Non-régression YAML + nouveau JSON, variantes suffixées comprises
    # (le suffixe d'environnement était déjà couvert côté .ya?ml).
    for chemin in (
        "cloudbuild.yaml",        # avant le lot : déjà CI
        "cloudbuild.yml",         # avant le lot : déjà CI
        "cloudbuild.prod.yaml",   # avant le lot : déjà CI
        "cloudbuild.json",        # lot 65
        "cloudbuild.prod.json",   # lot 65
    ):
        assert classify_path(chemin, "A")[0] == CAT_CI, chemin


def test_negatifs_pas_ci():
    # L'ancrage reste strict : ni extension étrangère, ni préfixe, ni
    # sous-dossier (Google Cloud Build attend le fichier à la racine —
    # comportement identique à celui déjà appliqué à cloudbuild.yaml).
    for chemin in (
        "cloudbuild.txt",
        "mycloudbuild.json",
        "cloudbuild.json.bak",
        "cloudbuild.yaml.orig",
        "infra/cloudbuild.json",
        "src/cloudbuild.yaml",
    ):
        assert classify_path(chemin, "A")[0] != CAT_CI, chemin


# ---------------------------------------------------------------------------
# 2. Barrière de bout en bout : classification -> politique
# ---------------------------------------------------------------------------


def test_barriere_bloque_cloudbuild_json_par_defaut():
    # Classification réelle puis politique : toucher cloudbuild.json bloque
    # (comme tout workflow CI), avec le chemin cité dans les raisons.
    categorie, _ = classify_path("cloudbuild.json", "M")
    assert categorie == CAT_CI
    decision = evaluate_policy(
        [DiffEntry("M", "cloudbuild.json", category=categorie)],
        mode="additions",
        allowed_paths=[],
    )
    assert decision.blocked
    assert any("cloudbuild.json" in raison for raison in decision.reasons)
    verdict = decision.files[0]
    assert verdict.action == ACTION_BLOCK
    assert verdict.exception == ""


def test_exception_glob_explicite_neutralise_et_trace():
    # CI = catégorie négociable : un glob autorisé neutralise le blocage MAIS
    # l'exception reste tracée dans le verdict et la décision.
    categorie, _ = classify_path("cloudbuild.json", "M")
    decision = evaluate_policy(
        [DiffEntry("M", "cloudbuild.json", category=categorie)],
        mode="additions",
        allowed_paths=["cloudbuild*"],
    )
    assert not decision.blocked
    assert decision.files[0].action == ACTION_SIGNAL
    assert decision.exceptions_used == ("cloudbuild.json → cloudbuild*",)


def test_sensibles_toujours_non_negociables():
    # Contraste du lot : contrairement à la CI, un fichier sensible reste
    # bloqué MÊME avec une exception « ** » (aucune exception ne neutralise).
    categorie, _ = classify_path(".env", "M")
    assert categorie == CAT_SENSITIVE
    decision = evaluate_policy(
        [DiffEntry("M", ".env", category=categorie)],
        mode="additions",
        allowed_paths=["**"],
    )
    assert decision.blocked
    assert decision.files[0].action == ACTION_BLOCK
    assert decision.exceptions_used == ()


# ---------------------------------------------------------------------------
# 3. Non-régression : familles CI antérieures et documentation
# ---------------------------------------------------------------------------


def test_familles_ci_anterieures_inchangees():
    # Toutes les familles couvertes avant le lot 65 le restent.
    for chemin in (
        ".gitlab-ci.yml",
        ".gitlab/ci/produit.yml",
        ".github/workflows/ci.yml",
        ".github/actions/etape/action.yml",
        ".circleci/config.yml",
        "Jenkinsfile",
        "Jenkinsfile.release",
        ".jenkinsfile",
        ".drone.yml",
        ".woodpecker.yml",
        ".woodpecker.pipeline.yml",
        ".travis.yml",
        "azure-pipelines.yml",
        "azure-pipelines.release.yaml",
        "bitbucket-pipelines.yml",
    ):
        assert classify_path(chemin, "A")[0] == CAT_CI, chemin


def test_lots_md_ligne_65_fidele():
    # La table LOTS documente le lot 65 (cloudbuild.json, suite, ancre README).
    lignes = (RACINE / "LOTS.md").read_text("utf-8").splitlines()
    ligne65 = [ligne for ligne in lignes if ligne.startswith("| 65 |")]
    assert len(ligne65) == 1, "la ligne du lot 65 doit apparaître exactement une fois"
    for attendu in (
        "cloudbuild.json",
        "cloudbuild.prod.json",
        "test_lot65_cloudbuild_json.py",
        "Barrière de publication",
    ):
        assert attendu in ligne65[0], f"token absent de la ligne 65 : {attendu}"
