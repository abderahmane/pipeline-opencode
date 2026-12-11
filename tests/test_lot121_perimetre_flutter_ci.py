"""Lot 121 : issues Flutter dans GitHub Actions — workflow `pipeline-flutter` et périmètre de repos.

Deux workflows se partagent le projet d'issues : `pipeline` (image Alpine : node, angular, spring) et
`pipeline-flutter` (mode agent, image Debian du SDK Flutter). Sans périmètre, chacun passait en status::error les
issues de l'autre (« absent de GITLAB_REPOS »). REPO_SCOPE_SKIP=true les laisse status::todo pour l'autre run.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from opencode_pipeline import pipeline
from opencode_pipeline.config import Config, RepoConfig

REPO = Path(__file__).resolve().parent.parent
PRINCIPAL = (REPO / ".github" / "workflows" / "pipeline.yml").read_text(encoding="utf-8")
FLUTTER = (REPO / ".github" / "workflows" / "pipeline-flutter.yml").read_text(encoding="utf-8")


def _cfg(*entries: str, skip: bool = True) -> Config:
    cfg = Config.__new__(Config)
    cfg.repos = [RepoConfig(*e.split(":")) for e in entries]
    cfg.repo_scope_skip = skip
    return cfg


def _t(num: int, repo: str) -> dict:
    return {"row_number": num, "Repo": repo}


# --- pipeline.py : périmètre ------------------------------------------------------------------------------------


def test_indicateur_faux_par_defaut_et_lu_depuis_l_environnement(monkeypatch):
    monkeypatch.delenv("REPO_SCOPE_SKIP", raising=False)
    assert Config().repo_scope_skip is False
    monkeypatch.setenv("REPO_SCOPE_SKIP", "true")
    assert Config().repo_scope_skip is True


def test_partage_par_perimetre():
    cfg = _cfg("videos-short:flutter")
    dedans, dehors = pipeline._split_by_repo_scope(
        cfg, [_t(1, "videos-short"), _t(2, "todo-backend"), _t(3, "videos-short,todo-backend"), _t(4, "")])
    assert [t["row_number"] for t in dedans] == [1, 4]       # sans label repo:: : la validation habituelle la refuse
    assert [t["row_number"] for t in dehors] == [2, 3]       # hors périmètre, mixte comprise


def test_tache_mixte_avertie(caplog):
    caplog.set_level("WARNING")
    pipeline._split_by_repo_scope(_cfg("videos-short:flutter"), [_t(9, "videos-short,todo-backend")])
    assert any("mélange" in r.message and "#9" in r.message for r in caplog.records)


def test_source_utilise_le_partage_seulement_avec_l_indicateur():
    src = (REPO / "opencode_pipeline" / "pipeline.py").read_text(encoding="utf-8")
    assert "if local_task is None and config.repo_scope_skip:" in src
    # le filtre précède la sélection du lot ET le refus des repos inconnus
    assert src.index("_split_by_repo_scope(config, tasks)") < src.index("batch = _reject_invalid_repo_tasks(")


# --- sonde GitLab : même règle, dans les deux workflows --------------------------------------------------------


def _sonde(workflow: str) -> str:
    m = re.search(r"<< 'PYSONDE'\n(.*?)\n\s*PYSONDE\n", workflow, re.S)
    assert m, "filtre de sonde absent"
    return textwrap.dedent(m.group(1))


def test_filtre_de_sonde_identique_dans_les_deux_workflows():
    assert _sonde(PRINCIPAL) == _sonde(FLUTTER)


def _lancer_sonde(workflow: str, issues: list[dict], *, repos: str, skip: str, tmp_path: Path) -> str:
    fichier = tmp_path / "r.json"
    fichier.write_text(json.dumps(issues), encoding="utf-8")
    env = {**os.environ, "REPONSE_FICHIER": str(fichier), "ALLOWED_AUTHORS": "", "GITLAB_REPOS": repos,
           "REPO_SCOPE_SKIP": skip}
    out = subprocess.run([sys.executable, "-I", "-c", _sonde(workflow)], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.mark.parametrize("workflow", [PRINCIPAL, FLUTTER], ids=["pipeline", "pipeline-flutter"])
def test_sonde_perimetre(workflow, tmp_path):
    issue_flutter = {"labels": ["status::todo", "repo::videos-short"], "author": {"username": "a"}}
    issue_alpine = {"labels": ["status::todo", "repo::todo-backend"], "author": {"username": "a"}}
    # sans périmètre : toute issue déclenche
    assert _lancer_sonde(workflow, [issue_alpine], repos="videos-short:flutter", skip="false", tmp_path=tmp_path) == "true"
    # avec périmètre : l'issue de l'autre run ne déclenche pas, la sienne oui
    assert _lancer_sonde(workflow, [issue_alpine], repos="videos-short:flutter", skip="true", tmp_path=tmp_path) == "false"
    assert _lancer_sonde(workflow, [issue_flutter], repos="videos-short:flutter", skip="true", tmp_path=tmp_path) == "true"
    assert _lancer_sonde(workflow, [issue_alpine, issue_flutter], repos="videos-short:flutter",
                         skip="true", tmp_path=tmp_path) == "true"


# --- workflow pipeline-flutter ----------------------------------------------------------------------------------


def _bloc(texte: str, debut: str, fin: str) -> str:
    return texte[texte.index(debut):texte.index(fin, texte.index(debut))]


def test_declencheurs_flutter_dispatch_seul_avec_sonde():
    on = _bloc(FLUTTER, "on:\n", "permissions:")
    assert "schedule:" not in on and "cron:" not in on   # le rythme vient de n8n (workflow_dispatch)
    assert "workflow_dispatch:" in on
    for entree in ("issue:", "resume:", "dry_run:", "sonde:"):
        assert entree in on
    assert "inputs.sonde == true" in FLUTTER


def test_meme_groupe_de_concurrence_pas_d_annulation():
    assert _bloc(FLUTTER, "concurrency:", "jobs:") == _bloc(PRINCIPAL, "concurrency:", "jobs:")
    assert "group: opencode-pipeline" in FLUTTER and "cancel-in-progress: false" in FLUTTER


def test_perimetre_et_images():
    assert "name: pipeline-flutter\n" in FLUTTER and "  pipeline-flutter:\n    runs-on: ubuntu-latest" in FLUTTER
    assert "GITLAB_REPOS: ${{ vars.GITLAB_REPOS_FLUTTER || '' }}" in FLUTTER
    assert "REPO_SCOPE_SKIP: 'true'" in FLUTTER
    assert "TASK_E2E_ENABLED: 'false'" in FLUTTER                     # E2E réservé à Angular
    assert "COMPOSE_FILES: -f docker-compose.egress.yml -f docker-compose.agent.yml -f docker-compose.flutter.yml" in FLUTTER
    assert "FLUTTER_VERSION: ${{ vars.FLUTTER_VERSION || '' }}" in FLUTTER
    assert "FLUTTER_SHA256_AMD64: ${{ vars.FLUTTER_SHA256_AMD64 || '' }}" in FLUTTER
    assert "make build RUNTIME=v1\n          make build-agent-flutter" in FLUTTER


def test_aucun_appel_compose_hors_mode_agent():
    """Tous les appels docker compose du job passent par $COMPOSE_FILES (jamais le seul fichier egress)."""
    appels = re.findall(r"^\s*(?:run: )?(docker compose [^\n]*)$", FLUTTER, re.M)
    assert appels, "aucun appel docker compose trouvé"
    for appel in appels:
        assert "docker compose $COMPOSE_FILES" in appel, appel
    assert "docker compose -f docker-compose.egress.yml" not in FLUTTER


def test_preuve_cgroup_sur_le_service_agent():
    assert "services = cfg.get('services')" in FLUTTER and "svc = services['agent']" in FLUTTER
    assert "services['pipeline']" not in FLUTTER
    assert re.search(r'-e PARENT_ATTENDU="\$PARENT" agent python3 -', FLUTTER)
    # le confinement reste obligatoire : aucune désactivation dans ce workflow
    code = "\n".join(ligne for ligne in FLUTTER.splitlines() if not ligne.lstrip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED" not in code


def test_config_ecc_amorcee_avant_le_demarrage_de_l_agent():
    i_amorce = FLUTTER.index("Amorce la config ECC de l'agent depuis l'image")
    assert "cp -rL /opt/ecc/opencode/. /out/" in FLUTTER
    assert "OPENCODE_ECC_DIR: ${{ github.workspace }}/.opencode-ecc-config" in FLUTTER
    assert i_amorce < FLUTTER.index("Démarre le proxy egress")
    assert FLUTTER.index("make build-agent-flutter") < i_amorce


def test_jeton_agent_propre_au_run_et_masque():
    assert "AGENT_RUNNER_TOKEN=$(openssl rand -hex 32)" in FLUTTER
    assert FLUTTER.index("::add-mask::$AGENT_RUNNER_TOKEN") < FLUTTER.index("printf 'AGENT_RUNNER_TOKEN=%s")
    assert "secrets.AGENT_RUNNER_TOKEN" not in FLUTTER
    assert "printf 'STATE_DIR=/state" in FLUTTER


def test_saute_en_silence_sans_repos_flutter_et_exige_la_version():
    assert 'echo "GITLAB_REPOS_FLUTTER non défini — pas de repo Flutter, run sauté."' in FLUTTER
    assert "github.event_name == 'workflow_dispatch' || vars.GITLAB_REPOS_FLUTTER != ''" in FLUTTER
    for nom in ("GITLAB_REPOS_FLUTTER", "FLUTTER_VERSION", "FLUTTER_SHA256_AMD64"):
        assert nom in FLUTTER.split("Variable(s) de dépôt manquante(s)")[0]


def test_memes_secrets_et_garde_auteurs_que_pipeline():
    sec = lambda t: sorted(set(re.findall(r"secrets\.([A-Z_]+)", t)))  # noqa: E731
    assert sec(FLUTTER) == sec(PRINCIPAL)
    assert "ALLOWED_AUTHORS est OBLIGATOIRE" in FLUTTER
    assert "permissions:\n  contents: read" in FLUTTER


def test_artefact_et_notification_distincts():
    assert "name: pipeline-flutter-logs" in FLUTTER and "name: pipeline-logs" in PRINCIPAL
    assert "pipeline opencode (Flutter)" in FLUTTER


def test_principal_ecrit_l_indicateur_dans_le_env_genere():
    assert "REPO_SCOPE_SKIP: ${{ vars.REPO_SCOPE_SKIP || 'false' }}" in PRINCIPAL
    assert 'ecrire REPO_SCOPE_SKIP "$REPO_SCOPE_SKIP"' in PRINCIPAL


def test_chaine_doc():
    lots = (REPO / "LOTS.md").read_text(encoding="utf-8")
    readme = " ".join((REPO / "GUIDE_COMPLET.md").read_text(encoding="utf-8").split())
    assert re.search(r"^\| 121 \|", lots, re.M)
    assert "## Issues Flutter dans GitHub Actions : le workflow `pipeline-flutter` (lot 121)" in readme.replace("  ", " ") or \
        "## Issues Flutter dans GitHub Actions" in (REPO / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    for terme in ("GITLAB_REPOS_FLUTTER", "REPO_SCOPE_SKIP", "FLUTTER_SHA256_AMD64"):
        assert terme in readme


# --- preuve cgroup : le résultat de la sonde doit décider du dénouement (constat réel du premier run Flutter) ----


def _segment_preuve(workflow: str) -> str:
    debut = workflow.index("          if docker compose ")
    fin = workflow.index("\n      - name: Démarre le proxy egress", debut)
    return textwrap.dedent(workflow[debut:fin].rstrip("\n") + "\n").replace("\n          ", "\n")


@pytest.mark.parametrize("workflow", [PRINCIPAL, FLUTTER], ids=["pipeline", "pipeline-flutter"])
def test_preuve_cgroup_pas_de_negation_inversee(workflow):
    """Constat réel (run GitHub, service agent) : la sonde imprimait « attach vérifié … filet opérationnel » puis l'étape
    échouait avec « Attach cgroup impossible ». Cause : `if ! docker compose run … ; then <succès> else <échec>` — la
    négation inversait les branches (succès → else, `$?` = 1 ; échec du conteneur → « Preuve complète »)."""
    assert "if ! docker compose" not in workflow
    assert "          if docker compose " in workflow


@pytest.mark.parametrize("workflow", [PRINCIPAL, FLUTTER], ids=["pipeline", "pipeline-flutter"])
@pytest.mark.parametrize("code_sonde,attendu_ok,motif", [
    (0, True, "Preuve complète"),
    (1, False, "Attach cgroup impossible"),
    (3, False, "PLACEMENT REFUSÉ"),
    (4, False, "POSSESSION DU MONTAGE REFUSÉE"),
    (7, False, "code 7 inattendu"),
])
def test_dénouement_de_la_preuve_rejoue_en_bash(workflow, code_sonde, attendu_ok, motif):
    """Le dénouement réel de l'étape, rejoué avec un faux `docker` qui renvoie le code de la sonde."""
    script = (
        "set -e\n"
        "docker() { cat > /dev/null; return \"$FAKE_CODE\"; }\n"
        "diagnostics_hote() { echo DIAGNOSTICS; }\n"
        "PARENT=opencodeagent.slice\nCOMPOSE_FILES='-f a.yml'\n"
        + _segment_preuve(workflow)
    )
    proc = subprocess.run(["bash", "-c", script], env={**os.environ, "FAKE_CODE": str(code_sonde)},
                          capture_output=True, text=True)
    sortie = proc.stdout + proc.stderr
    assert (proc.returncode == 0) is attendu_ok, sortie
    assert motif in sortie, sortie
    assert ("DIAGNOSTICS" in sortie) is (not attendu_ok)
