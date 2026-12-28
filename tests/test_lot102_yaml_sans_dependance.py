"""Lot 102 — la suite lit les workflows sans dépendance YAML tierce.

Constat (make test sur l'image de test, opérateur) : `docker run --rm
opencode-pipeline-test` mourait À LA COLLECTE — ImportError collectant
tests/test_lot101_workflow_pipeline_env.py : « ModuleNotFoundError: No
module named 'yaml' » — 1 error, la suite entière interrompue AVANT le
premier test. Le lot 101 avait fait importer PyYAML à son test : module
tiers ABSENT de requirements*.txt/lock (l'installation de l'image est
épinglée --require-hashes, aucun paquet yaml au contrat). L'atelier ne
voyait rien parce que son interpréteur avait PyYAML « par hasard » — la
famille exacte du défaut lot 100, en miroir : un test ne présuppose ni
l'ABSENCE d'un binaire que le projet installe (lot 100), ni la PRÉSENCE
d'un module que le projet n'installe pas (lot 102).

Ce fichier pose les gardes qui rendent la classe de défaut impossible :
  1. YAML — aucun module de tests/ n'importe yaml (import/from/__import__) ;
  2. MANIFESTS — PyYAML (tout paquet yaml*) reste absent des manifests et
     lockfiles : le « correctif par ajout de dépendance » est interdit ;
  3. IMPORTS — tout module tiers importé par tests/ est déclaré dans
     requirements*.txt/lock (pytest, requests) : un import qui ne passe
     que par le hasard de l'atelier ne peut plus se cacher ;
  4. LECTEUR — refus bruyant des constructions hors sous-ensemble (flux,
     ancre/alias, tabulation, clé sans bloc, indicateur autre que `|`,
     échappement) et lecture exacte d'un cas couvert complet ;
  5. VRAI WORKFLOW — le lecteur expose les points d'accès du contrat ;
  6. DOC — LOTS.md (ligne 102) et README (§ lot 102) racontent l'incident.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest
from test_lot101_workflow_pipeline_env import WORKFLOW, _lire_workflow

TESTS = Path(__file__).resolve().parent
RACINE = TESTS.parent

# Import tiers, y compris en profondeur de fonction : le module racine est
# capturé. Un import « caché » dans un corps de fonction tue la collecte
# exactement comme un import de tête — la garde le voit pareillement.
def _modules_importes(texte: str) -> set[str]:
    """Inspect real Python imports, including nested and comma-separated ones.

    String literals (embedded JS, fixture code) are not Python imports.
    """
    modules: set[str] = set()
    for node in ast.walk(ast.parse(texte)):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module.split('.')[0])
    return modules


MANIFESTS = (
    "requirements.txt",
    "requirements-dev.txt",
    "requirements-audit.txt",
    "requirements.lock",
    "requirements-dev.lock",
    "requirements-audit.lock",
)

# Fichiers du DÉPÔT importables par les tests (main.py, watchdog.py, ...) :
# du code projet, pas des dépendances — ils ne figurent dans aucun manifest.
FICHIERS_PROJET = {
    "opencode_pipeline",
    "main",
    "main_v2",
    "debug_task",
    "watchdog",
    "smoke_test",
    "check_env",
    "check_docker_coherence",
}

# Deux formes légitimes que le balayage ne peut pas deviner seul :
#   - « tests » : l'espace de noms local tests/ (import entre fichiers de
#     tests par leur chemin package : from tests.test_pipeline_flow import ...,
#     test_lot1_audit:153) ;
#   - « dotenv » : le nom d'IMPORT du paquet python-dotenv (déclaré —
#     nom de distribution ≠ nom de module).
# Les recettes ajoutées aux lots 9–16 sont des packages locaux explicites,
# pas des dépendances tierces. Les tests importent leurs noms qualifiés.
NAMESPACE_LOCAL = {"tests", "benchmarks", "scripts"}
ALIAS_IMPORT = {"dotenv": "python_dotenv"}


def _paquets_declares() -> set[str]:
    """Noms de paquets des manifests/locks (normalisés : -, casse)."""
    declares: set[str] = set()
    for nom in MANIFESTS:
        for ligne in (RACINE / nom).read_text(encoding="utf-8").splitlines():
            candidat = ligne.strip()
            if not candidat or candidat.startswith(("-", "#")):
                continue
            declares.add(
                re.split(r"[=\[>< !]", candidat, maxsplit=1)[0].lower().replace("-", "_")
            )
    return declares


# --- 1. Aucun import de yaml dans tests/ -------------------------------------


def test_aucun_import_yaml_dans_les_tests():
    """Les tests lisent les YAML sans dépendance tierce (pattern lot 88 :
    lecture texte ; lecteur minimal lot 101/102). import, from et
    __import__ sont couverts, à n'importe quelle profondeur."""
    motifs = (
        re.compile(r"^\s*(?:import\s+yaml|from\s+yaml)\b", re.MULTILINE),
        re.compile(r"__import__\(\s*[\"']yaml[\"']"),
    )
    coupables: list[str] = []
    for chemin in sorted(TESTS.glob("*.py")):
        texte = chemin.read_text(encoding="utf-8")
        for motif in motifs:
            for m in motif.finditer(texte):
                ligne = texte[: m.start()].count("\n") + 1
                coupables.append(f"{chemin.name}:{ligne}")
    assert not coupables, (
        "un import yaml dans tests/ tue la collecte là où PyYAML manque "
        "(incident lot 102) — coupables : " + ", ".join(coupables)
    )


# --- 2. PyYAML interdit dans les manifests et lockfiles -----------------------


def test_pyyaml_interdit_dans_les_manifests():
    """Le « correctif par ajout de dépendance » est interdit : PyYAML ne
    doit JAMAIS rejoindre requirements*.txt/lock pour satisfaire un test —
    le besoin (lire le workflow) est couvert par le lecteur minimal du
    lot 101, et une dépendance coûte poids + cérémonie de hachages."""
    coupables: list[str] = []
    for nom in MANIFESTS:
        chemin = RACINE / nom
        assert chemin.is_file(), f"manifest attendu : {nom}"
        for n, ligne in enumerate(chemin.read_text(encoding="utf-8").splitlines(), 1):
            if "yaml" in ligne.lower():
                coupables.append(f"{nom}:{n} : {ligne.strip()}")
    assert not coupables, (
        "aucun paquet yaml* dans les manifests/locks (le lecteur minimal "
        "lot 101 couvre le besoin de lecture) : " + " ; ".join(coupables)
    )


# --- 3. Tout import tiers des tests est déclaré -------------------------------


def test_tout_import_tier_des_tests_est_declare():
    """Tout module racine importé par un fichier de tests/ (hors stdlib,
    hors code projet, hors modules test_* locaux) doit figurer dans un
    manifest — sinon il ne passe que parce que l'atelier l'a « par
    hasard », et la collecte meurt sur l'image (incident lot 102)."""
    declares = _paquets_declares()
    admis = set(sys.stdlib_module_names) | FICHIERS_PROJET | NAMESPACE_LOCAL
    orphelins: list[str] = []
    for chemin in sorted(TESTS.glob("*.py")):
        for module in sorted(_modules_importes(chemin.read_text(encoding="utf-8"))):
            if module in admis or module.startswith("test_"):
                continue
            if ALIAS_IMPORT.get(module, module.lower().replace("-", "_")) not in declares:
                orphelins.append(f"{chemin.name} : {module}")
    assert not orphelins, (
        "imports tiers non déclarés dans requirements* — déclarer ou "
        "retirer (un hasard d'atelier n'est pas un contrat) : "
        + ", ".join(orphelins)
    )


def test_imports_reels_et_fixtures_javascript():
    source = "\n".join([
        "import os, dependency_a.submodule",
        "def nested():",
        "    from dependency_b.submodule import thing",
        "    import dependency_c",
        "javascript = \"import assert from 'node:assert/strict';\"",
        "from .local import something",
    ])
    assert _modules_importes(source) == {"os", "dependency_a", "dependency_b", "dependency_c"}


# --- 4. Le lecteur refuse bruyamment le hors sous-ensemble --------------------

HORS_SOUS_ENSEMBLE = {
    "flux-liste": "a: [1, 2]\n",
    "flux-mapping": "a: {b: 1}\n",
    "ancre": "a: &anc b\n",
    "alias": "a: *anc\n",
    "tabulation": "a:\n\tb: c\n",
    "indicateur-plie": "a: >-\n  plie\n",
    "indicateur-cherche": "a: |2\n   x\n",
    "echappement": 'a: "x\\ty"\n',
    "cle-sans-bloc": "a:\nb: c\n",
    "racine-sequence": "- a\n- b\n",
}


@pytest.mark.parametrize("cas", sorted(HORS_SOUS_ENSEMBLE))
def test_lecteur_refuse_hors_sous_ensemble(cas, tmp_path):
    """Toute construction YAML hors sous-ensemble lève — une dérive de
    structure du workflow ne peut pas passer inaperçue (échec bruyant)."""
    chemin = tmp_path / "hors.yml"
    chemin.write_text(HORS_SOUS_ENSEMBLE[cas], encoding="utf-8")
    with pytest.raises(ValueError):
        _lire_workflow(chemin)


def test_lecteur_lit_le_sous_ensemble_complet(tmp_path):
    """Le cas couvert complet : mapping imbriqué, séquence d'items
    multi-clés, bloc scalaire `|` (lignes internes verbatim — leurs `#`
    sont du shell), commentaires pleine ligne, quotés, scalaire toujours
    en `str` (aucune interprétation booléenne/numérique), `on` reste "on",
    ordre des clés conservé."""
    texte = (
        "# commentaire racine\n"
        "nom: sonde\n"
        "on:\n"
        "  schedule:\n"
        "    # commentaire imbriqué\n"
        '    - cron: "0 * * * *"\n'
        "  workflow_dispatch:\n"
        "    inputs:\n"
        "      issue:\n"
        "        description: \"Numéro d'issue\"\n"
        "        required: false\n"
        "        default: \"\"\n"
        "corps:\n"
        "  - name: première étape\n"
        "    if: ${{ github.event_name == 'schedule' }}\n"
        "    run: |\n"
        "      ligne une # pas un commentaire YAML\n"
        "      ligne deux\n"
        "\n"
        "      ligne trois (après vide)\n"
        "  - name: seconde\n"
        "    avec:\n"
        "      chemin: |\n"
        "        x\n"
        "        y\n"
        "citation: \"double # quoté\"\n"
        "simple: 'simple'\n"
        "vide: \"\"\n"
        "nombre: 240\n"
    )
    chemin = tmp_path / "w.yml"
    chemin.write_text(texte, encoding="utf-8")
    w = _lire_workflow(chemin)
    assert list(w) == ["nom", "on", "corps", "citation", "simple", "vide", "nombre"]
    assert w["nom"] == "sonde"
    assert w["on"]["schedule"] == [{"cron": "0 * * * *"}]
    inputs = w["on"]["workflow_dispatch"]["inputs"]["issue"]
    assert inputs["description"] == "Numéro d'issue"
    assert inputs["required"] == "false"    # str : aucune coercion booléenne
    assert inputs["default"] == ""
    etapes = w["corps"]
    assert etapes[0]["name"] == "première étape"
    assert etapes[0]["run"] == (
        "ligne une # pas un commentaire YAML\nligne deux\n\nligne trois (après vide)"
    )
    assert etapes[1]["avec"]["chemin"] == "x\ny"
    assert w["citation"] == "double # quoté"
    assert w["simple"] == "simple"
    assert w["vide"] == ""
    assert w["nombre"] == "240"             # str : conversion au point d'usage


# --- 5. Le lecteur lit le vrai workflow ---------------------------------------


def test_lecteur_sur_le_vrai_workflow():
    """Les points d'accès du contrat (env du job, steps ordonnés, timeout)
    sont lisibles par le lecteur minimal — le fichier réel reste dans le
    sous-ensemble couvert."""
    w = _lire_workflow(WORKFLOW)
    job = w["jobs"]["pipeline"]
    assert "MODEL_DEV" in job["env"] and "ALLOWED_AUTHORS" in job["env"]
    assert len(job["env"]) >= 40
    assert job["steps"][0]["name"].startswith("Exige ALLOWED_AUTHORS")
    # Sous-ensemble : tout scalaire est un str, conversion explicite.
    assert job["timeout-minutes"] == "${{ fromJSON(vars.V1_JOB_TIMEOUT_MINUTES || '240') }}"


# --- 6. La documentation raconte l'incident -----------------------------------


def test_lots_md_raconte_le_lot_102():
    lignes = [
        ligne
        for ligne in (RACINE / "LOTS.md").read_text(encoding="utf-8").splitlines()
        if ligne.startswith("| 102 ")
    ]
    assert lignes, "LOTS.md : la ligne 102 est absente"
    assert "yaml" in lignes[0].lower(), "la ligne 102 doit nommer la cause yaml"


def test_readme_raconte_le_lot_102():
    texte = (RACINE / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    assert re.search(r"^## .+\(lot 102\)", texte, re.MULTILINE), (
        "README : la section « (lot 102) » est absente"
    )
    assert "PyYAML" in texte, "README : l'incident PyYAML doit être raconté"
