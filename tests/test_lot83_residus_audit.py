"""Lot 83 — derniers résidus de l'audit externe (CFG-06, CHN-04, VIE-09).

   CFG-06 : check_docker_coherence.py ne laisse plus rien passer en silence —
     requirements-audit sous le contrôle pins ↔ lock ↔ --hash, Dockerfile.test
     couvert (FROM « ${BASE_IMAGE} » gardé, ARG BASE_IMAGE exigé, doublons
     ARG), ARG en casse non canonique détectés, références ${VAR}/$VAR jamais
     déclarées détectées, instructions FROM/ARG/COPY reconnues quelle que soit
     leur casse ;
   CHN-04 : le lint et le typage ne sont plus permissifs — ruff gagne les
     familles B (bugbear), UP (pyupgrade), I (imports), W (pycodestyle) avec
     les écartements documentés ; mypy gagne disallow_untyped_defs et quatre
     drapeaux strict, avec les restes mesurés écrits dans mypy.ini ; les
     pièges B023 de pipeline.py sont liés explicitement (défauts d'argument) ;
   VIE-09 : le visualiseur s'arrête proprement (SIGINT/SIGTERM → server.close,
     connexions inactives fermées, garde-fou 5 s) — le comportement réel est
     prouvé par tests/test_viewer_lot83.cjs ; ici, le garde de lecture des
     sources.

Les tests de défauts suivent le motif lot 46 : arbre minimal copié du dépôt
réel puis muté (aucun réseau, aucun docker).
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
_SCRIPT = RACINE / "scripts" / "check_docker_coherence.py"

_spec = importlib.util.spec_from_file_location("check_docker_coherence_lot83", _SCRIPT)
assert _spec is not None and _spec.loader is not None
coherence = importlib.util.module_from_spec(_spec)
sys.modules["check_docker_coherence_lot83"] = coherence
_spec.loader.exec_module(coherence)


def _arbre_copie(tmp_path: Path) -> Path:
    """Copie de travail du dépôt réel (sans caches ni données), pour muter."""
    racine = tmp_path / "depot"
    shutil.copytree(
        RACINE, racine,
        ignore=shutil.ignore_patterns(
            ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache", "data",
            "node_modules", "__pycache__", ".pipeline-logs", "download", "tests"),
        dirs_exist_ok=True,
    )
    return racine


def _problemes(racine: Path) -> list[str]:
    return [p for v in coherence.verifier(racine) for p in v.problemes]


# ---------------------------------------------------------------------------
# CFG-06 — le chemin vert reste vert (six familles, zéro faux positif)
# ---------------------------------------------------------------------------

def test_chemin_vert_six_familles_dont_arguments():
    familles = coherence.verifier(RACINE)
    noms = [v.nom for v in familles]
    assert any("arguments des Dockerfiles" in n for n in noms), noms
    for v in familles:
        assert v.ok, f"{v.nom} : {v.problemes}"


def test_lignes_effectives_joind_les_continuations_et_ignorre_les_commentaires():
    texte = (
        "# ARG FANTOME=x  (commentaire : ne déclare rien)\n"
        "ENV A=1 \\\n"
        "    B=2 \\\n"
        "    C=3\n"
        "RUN echo \"$B\"  # instruction jointe en une ligne\n"
    )
    lignes = coherence._lignes_effectives(texte)
    assert lignes == ['ENV A=1  B=2  C=3', 'RUN echo "$B"  # instruction jointe en une ligne']


def test_verifier_args_sur_mini_dockerfile_synthetique(tmp_path):
    df = tmp_path / "Dockerfile"
    df.write_text(
        "ARG IMAGE_BASE=debian:12\n"
        "arg mon_arg_majuscule=1.0\n"          # casse non canonique
        "ARG DOUBLON=a\n"
        "ARG DOUBLON=b\n"                       # doublon valué
        "ENV PREFIXE=/opt\n"
        "FROM ${IMAGE_BASE}\n"
        "RUN policy_rc=1; for c in a b; do echo \"$c:$PREFIXE:$INCONNUE\"; done\n",
        encoding="utf-8",
    )
    (tmp_path / "Dockerfile.test").write_text(
        "ARG BASE_IMAGE=opus:1\nFROM ${BASE_IMAGE}\n", encoding="utf-8")
    verif = coherence.Verification("test")
    coherence.verifier_args(tmp_path, verif)
    tout = "\n".join(verif.problemes)
    assert "mon_arg_majuscule" in tout and "casse non canonique" in tout
    assert "DOUBLON déclaré 2 fois" in tout
    assert "INCONNUE" in tout and "silencieusement vide" in tout
    # les variables légitimes ne déclenchent RIEN : PREFIXE (ENV), IMAGE_BASE
    # (ARG), c (boucle for), policy_rc (affectation shell locale)
    for legitime in ("PREFIXE", "IMAGE_BASE", "« $c »", "policy_rc"):
        assert legitime not in tout, legitime


def test_requirements_audit_divergent_est_detecte(tmp_path):
    racine = _arbre_copie(tmp_path)
    txt = racine / "requirements-audit.txt"
    txt.write_text(txt.read_text(encoding="utf-8").replace(
        "pip-audit==2.10.1", "pip-audit==9.9.9"), encoding="utf-8")
    problemes = _problemes(racine)
    assert any("pip-audit" in p and "requirements-audit" in p for p in problemes), problemes


def test_from_du_dockerfile_test_anonyme_est_refuse(tmp_path):
    racine = _arbre_copie(tmp_path)
    df = racine / "Dockerfile.test"
    df.write_text(df.read_text(encoding="utf-8").replace(
        "FROM ${BASE_IMAGE}", "FROM node:24-alpine"), encoding="utf-8")
    problemes = _problemes(racine)
    assert any("${BASE_IMAGE}" in p for p in problemes), problemes


def test_instruction_copy_en_minuscules_est_vue(tmp_path):
    racine = _arbre_copie(tmp_path)
    df = racine / "Dockerfile"
    df.write_text(df.read_text(encoding="utf-8")
                  + "\ncopy fichier_fantome_lot83.py /app/\n", encoding="utf-8")
    problemes = _problemes(racine)
    assert any("fichier_fantome_lot83.py" in p for p in problemes), problemes


def test_doublon_arg_value_dans_dockerfile_test_est_detecte(tmp_path):
    racine = _arbre_copie(tmp_path)
    df = racine / "Dockerfile.test"
    df.write_text(df.read_text(encoding="utf-8")
                  + "\nARG BASE_IMAGE=autre-image:tag\n", encoding="utf-8")
    problemes = _problemes(racine)
    assert any("BASE_IMAGE déclaré 2 fois" in p for p in problemes), problemes


def test_script_reel_sort_zero_sur_le_depot():
    processus = subprocess.run([sys.executable, str(_SCRIPT)], cwd=RACINE,
                               capture_output=True, text=True)
    assert processus.returncode == 0, f"{processus.stdout}\n{processus.stderr}"


# ---------------------------------------------------------------------------
# CHN-04 — le lint et le typage ne sont plus permissifs (gardes de config)
# ---------------------------------------------------------------------------

def test_ruff_selectionne_bugbear_pyupgrade_imports_pycodestyle():
    import tomllib
    config = tomllib.loads((RACINE / "ruff.toml").read_text(encoding="utf-8"))
    select = config["lint"]["select"]
    for famille in ("B", "UP", "I", "W"):
        assert famille in select, f"{famille} absente de ruff.toml ({select})"
    # les écartements restent DOCUMENTÉS dans le fichier (pas un oublí muet) :
    brut = (RACINE / "ruff.toml").read_text(encoding="utf-8")
    for motif in ("ARG", "PLR", "SIM"):
        assert motif in brut, f"famille {motif} écartée sans motif écrit"


def test_mypy_dureci_cinq_drapeaux_et_perimetre_etendu():
    brut = (RACINE / "mypy.ini").read_text(encoding="utf-8")
    for drapeau in ("disallow_untyped_defs", "strict_equality", "no_implicit_reexport",
                    "disallow_untyped_decorators", "disallow_subclassing_any"):
        assert f"{drapeau} = True" in brut, drapeau
    assert "scripts/check_docker_coherence.py" in brut.split("warn_return_any")[0], \
        "check_docker_coherence.py doit figurer dans files"
    # les restes vers --strict sont MESURÉS et écrits (pas un abandon silencieux)
    for motif in ("disallow_any_generics", "warn_unreachable", "361"):
        assert motif in brut, motif


def test_b023_pipeline_lie_les_valeurs_par_defauts_dargument():
    source = (RACINE / "opencode_pipeline" / "pipeline.py").read_text(encoding="utf-8")
    assert "_budget: budgets.TaskBudget = task_budget" in source
    assert "_ligne: int = row" in source and "_repo: str = repo_name" in source
    assert "_empreintes: list[str | None] = empreintes_pre_tests" in source


def test_zip_strict_sur_les_deux_sites():
    assert "dict(zip(paths, shas, strict=True))" in \
        (RACINE / "opencode_pipeline" / "publish_gate.py").read_text(encoding="utf-8")
    coherent = _SCRIPT.read_text(encoding="utf-8")
    assert "verifier_cablage,\n                                          verifier_args)," in coherent or \
        "strict=True" in coherent


# ---------------------------------------------------------------------------
# VIE-09 — garde de lecture des sources du visualiseur
# ---------------------------------------------------------------------------

def test_log_viewer_enregistre_l_arret_propre():
    source = (RACINE / "log-viewer.js").read_text(encoding="utf-8")
    assert "process.on('SIGTERM'" in source
    assert "process.on('SIGINT'" in source
    assert "server.close(" in source
    assert "closeIdleConnections" in source and "closeAllConnections" in source
    assert "arretPropre" in source
