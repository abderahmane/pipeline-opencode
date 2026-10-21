"""Lot 112 — l'attach cgroup est PROUVÉ, pas supposé.

Constat (runner GitHub, premier cycle réel) : la première commande de l'agent
atteint le lancement et meurt à 0,0 s — « CgroupRequiredError: attach cgroup
impossible », exit_code=126. Le sous-groupe était bien créé (mkdir OK) mais
l'écriture du pid dans cgroup.procs était refusée (EACCES) : le conteneur du
pipeline vit dans le scope cgroup du démon Docker, HORS du sous-arbre délégué
monté comme /sys/fs/cgroup ; cgroup v2 exige l'écriture sur cgroup.procs de
l'ANCÊTRE COMMUN source/destination — ici la racine cgroup, propriété de root.
Le chown du sous-arbre ne suffit donc pas, et deux angles morts l'avaient
laissée passer : attach() journalisait en DEBUG (invisible dans les logs du
run) et readiness() ne sondait qu'un mkdir/rmdir — un faux « filet
opérationnel ».

Correctifs verrouillés ici (tous hermétiques : racine cgroup factice dans un
répertoire temporaire, AUCUNE dépendance à root ni à un cgroup réel) :
  1. attach() journalise l'échec en WARNING (chemin, pid, errno/strerror) et
     mémorise la cause (attach_error) ; CgroupRequiredError (procgroup) porte
     cette cause ET la remédiation (le processus du pipeline doit RÉSIDER dans
     le sous-arbre délégué) — l'enfant est tué, le groupe nettoyé ;
  2. readiness() fait un VRAI attach : enfant jetable (python -c sleep, sa
     propre session) attaché par le MÊME code qu'une exécution réelle, puis
     tué, récupéré, sous-groupe supprimé — zéro résidu, y compris en cas
     d'échec partiel ;
  3. le précontrôle mono-conteneur (config_check.check_cgroup_filet, ajouté à
     run_all_checks) échoue CRITIQUEMENT quand required && !ready — l'échec
     apparaît AVANT de toucher au statut d'une issue ;
  4. l'infrastructure de délégation (compose cgroup_parent + CGROUP_DELEGUE
     alignés, contrôleurs à la racine ET dans le sous-arbre, étape de preuve
     du workflow) est verrouillée statiquement — jamais de
     PIPELINE_CGROUP_REQUIRED=false posé dans le workflow.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from opencode_pipeline import cgroups, config_check, procgroup
from opencode_pipeline.procgroup import CgroupRequiredError

ROOT = Path(__file__).resolve().parent.parent


def racine_factice(tmp_path: Path) -> Path:
    """Racine cgroup v2 factice : cgroup.controllers suffit à la sonde (le
    sous-groupe est créé par le code testé, ses fichiers par les writes réels)."""
    racine = tmp_path / "delegue"
    racine.mkdir()
    (racine / "cgroup.controllers").write_text("cpuset cpu memory pids\n")
    return racine


# --- 1. attach() : WARNING visible + cause mémorisée ---------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root contourne chmod 555 : test sans objet (lancer en utilisateur normal)")
def test_attach_eacces_warning_chemin_pid_errno(tmp_path, caplog):
    """Le constat runner, au niveau du module : l'écriture refusée est vue en
    WARNING avec le chemin, le pid et l'errno/strerror (DEBUG = invisible)."""
    groupe = tmp_path / "opencode-pipeline.4242.1"
    groupe.mkdir()
    groupe.chmod(0o555)
    try:
        with caplog.at_level(logging.WARNING, logger="opencode_pipeline.cgroups"):
            ok = cgroups.RunCgroup(groupe).attach(4242)
    finally:
        groupe.chmod(0o755)
    assert ok is False
    assert any(r.levelno == logging.WARNING and "[cgroup] attach du pid 4242" in r.message
               and str(groupe) in r.message and "errno=13" in r.message
               and "Permission denied" in r.message
               for r in caplog.records), caplog.text


@pytest.mark.skipif(os.geteuid() == 0, reason="root contourne chmod 555 : test sans objet (lancer en utilisateur normal)")
def test_attach_eacces_memoirise_la_cause(tmp_path):
    """La cause noyau (errno/strerror) reste lisible après l'échec : c'est elle
    que CgroupRequiredError et readiness() portent au précontrôle."""
    groupe = tmp_path / "opencode-pipeline.4242.2"
    groupe.mkdir()
    groupe.chmod(0o555)
    try:
        sonde = cgroups.RunCgroup(groupe)
        assert sonde.attach(4242) is False
        assert sonde.attach_error is not None
        assert "Permission denied" in sonde.attach_error and "[Errno 13]" in sonde.attach_error
    finally:
        groupe.chmod(0o755)


def test_attach_succes_ne_memoirise_rien(tmp_path):
    groupe = tmp_path / "opencode-pipeline.4242.3"
    groupe.mkdir()
    sonde = cgroups.RunCgroup(groupe)
    assert sonde.attach(4242) is True   # racine factice : write réel dans le tmp_path
    assert sonde.attach_error is None
    assert (groupe / "cgroup.procs").read_text() == "4242\n"


# --- 2. procgroup : CgroupRequiredError avec la cause + l'enfant tué -----------------


def test_cgroup_required_error_porte_la_cause_et_la_remediation(monkeypatch):
    """L'attach échoue après Popen : la commande de l'agent est tuée avant
    exécution et l'erreur nomme la cause (ex. « Permission denied ») ET le
    remède structurel (le pipeline doit résider dans le sous-arbre délégué)."""
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)

    class _MauvaisAttach(cgroups.RunCgroup):
        def attach(self, pid: int) -> bool:
            self.attach_error = "PermissionError: [Errno 13] Permission denied"
            return False

        def kill_and_clean(self) -> int:
            return 0

    mauvais = _MauvaisAttach(Path("/x/opencode-pipeline.1.2"))
    monkeypatch.setattr(procgroup.cgroups, "create_run_cgroup", lambda *a, **k: mauvais)
    with pytest.raises(CgroupRequiredError) as exc:
        procgroup.run_in_process_group(["sleep", "30"], require_cgroup=True, capture_output=True)
    message = str(exc.value)
    assert "attach cgroup impossible" in message
    assert "PermissionError: [Errno 13] Permission denied" in message
    assert "RÉSIDER dans le sous-arbre" in message
    assert "cgroup_parent" in message and "PIPELINE_CGROUP_REQUIRED=false" in message


def test_cgroup_required_error_sans_cause_reste_actionnable(monkeypatch):
    """Un attach qui échoue sans cause mémorisée (classe de test, héritage) ne
    produit pas un message muet : « cause noyau inconnue » est nommée."""
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)

    class _Muet(cgroups.RunCgroup):
        def attach(self, pid: int) -> bool:
            return False

        def kill_and_clean(self) -> int:
            return 0

    monkeypatch.setattr(procgroup.cgroups, "create_run_cgroup", lambda *a, **k: _Muet(Path("/x/run")))
    with pytest.raises(CgroupRequiredError) as exc:
        procgroup.run_in_process_group(["sleep", "30"], require_cgroup=True, capture_output=True)
    assert "cause noyau inconnue" in str(exc.value)


# --- 3. readiness() : le VRAI attach, sans résidu ------------------------------------


def test_readiness_pret_attach_verifie_et_sans_residu(tmp_path):
    """Tout passe : l'attach est réellement fait (le pid de l'enfant jetable a
    transité par cgroup.procs du sous-groupe), puis TOUT est nettoyé — le
    sous-groupe disparaît, l'enfant est tué et récupéré, aucun pid résiduel."""
    racine = racine_factice(tmp_path)
    vus: list[int] = []
    enfants: list[subprocess.Popen[Any]] = []

    attach_original = cgroups.RunCgroup.attach
    popen_original = cgroups.subprocess.Popen

    def espion(self, pid: int) -> bool:
        vus.append(pid)
        return attach_original(self, pid)   # le VRAI write (fichier réel dans tmp_path)

    def popen_espion(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = popen_original(*args, **kwargs)
        enfants.append(proc)
        return proc

    monkey = pytest.MonkeyPatch()
    monkey.setattr(cgroups.RunCgroup, "attach", espion)
    monkey.setattr(cgroups.subprocess, "Popen", popen_espion)
    try:
        pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    finally:
        monkey.undo()
    assert pret, detail
    assert "opérationnel" in detail and str(racine) in detail
    assert "attach vérifié" in detail
    assert len(vus) == 1 and vus[0] > 0   # un enfant jetable a bien été attaché
    # L'enfant jetable est mort ET récupéré (kill + wait dans le finally) :
    # poll() rend son code de sortie — un enfant vivant rendrait None.
    assert len(enfants) == 1 and enfants[0].poll() is not None
    # La sonde ne laisse rien derrière elle : le sous-groupe est supprimé.
    assert [p.name for p in racine.iterdir()] == ["cgroup.controllers"]


def test_readiness_ko_quand_mkdir_ok_et_attach_refuse(tmp_path, caplog):
    """LE constat runner, reproduit hermétiquement : le sous-groupe se crée
    (mkdir OK — c'est ce que l'ancienne sonde testait, d'où son faux « prêt »)
    mais l'attach est refusé → readiness KO, cause et remède dans le détail,
    aucune trace du sous-groupe derrière la sonde."""
    racine = racine_factice(tmp_path)

    def attach_refuse(self, pid: int) -> bool:
        self.attach_error = "PermissionError: [Errno 13] Permission denied"
        return False

    monkey = pytest.MonkeyPatch()
    monkey.setattr(cgroups.RunCgroup, "attach", attach_refuse)
    try:
        pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    finally:
        monkey.undo()
    assert not pret
    assert "attach refusé sous" in detail and "PermissionError: [Errno 13] Permission denied" in detail
    assert "ancêtre commun" in detail and "cgroup_parent" in detail
    assert "PIPELINE_CGROUP_REQUIRED=false" in detail
    # Aucun résidu : le sous-groupe créé par la sonde est supprimé même en échec.
    assert [p.name for p in racine.iterdir()] == ["cgroup.controllers"]


def test_readiness_kill_false_reste_un_refus_nomme():
    pret, detail = cgroups.readiness({"PIPELINE_CGROUP_KILL": "false"})
    assert not pret
    assert "PIPELINE_CGROUP_KILL=false" in detail


# --- 4. Le précontrôle mono-conteneur échoue AVANT de toucher aux issues -------------


def test_check_cgroup_filet_ko_est_critique(monkeypatch):
    """required=true (défaut) et filet refusé : check CRITIQUE — --check-config
    (run_all_checks) refuse le run avant toute action distante."""
    monkeypatch.setattr(config_check.cgroups, "readiness",
                        lambda environ=None: (False, "attach refusé sous /sys/fs/cgroup "
                                                  "(PermissionError: [Errno 13] Permission denied)"))
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)
    resultat = config_check.check_cgroup_filet()
    assert resultat.ok is False and resultat.critical is True
    assert "Permission denied" in resultat.detail and "TOUTE commande de l'agent sera refusée" in resultat.detail


def test_check_cgroup_filet_optout_est_non_critique(monkeypatch):
    monkeypatch.setattr(config_check.cgroups, "readiness",
                        lambda environ=None: (False, "attach refusé sous /x (PermissionError)"))
    monkeypatch.setenv("PIPELINE_CGROUP_REQUIRED", "false")
    resultat = config_check.check_cgroup_filet()
    assert resultat.critical is False
    assert "PIPELINE_CGROUP_REQUIRED=false" in resultat.detail


def test_check_cgroup_filet_pret_reste_ok(monkeypatch):
    monkeypatch.setattr(config_check.cgroups, "readiness",
                        lambda environ=None: (True, "attach vérifié sous /sys/fs/cgroup : filet opérationnel"))
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)
    resultat = config_check.check_cgroup_filet()
    assert resultat.ok is True and "attach vérifié" in resultat.detail


def test_run_all_checks_comporte_le_check_cgroup(config, monkeypatch):
    """Le check est branché dans run_all_checks (--check-config) : le label est
    visible et le détail de la sonde atteint l'opérateur."""
    monkeypatch.setattr(config_check.cgroups, "readiness",
                        lambda environ=None: (True, "attach vérifié (test) : filet opérationnel"))
    labels = [r.label for r in config_check.run_all_checks(config)]
    assert any("cgroup" in label.lower() for label in labels)


# --- 5. L'infrastructure de délégation est verrouillée statiquement -----------------


def test_compose_le_conteneur_vit_dans_le_sous_arbre():
    """Les DEUX compose font vivre le conteneur DANS le sous-arbre délégué
    (cgroup_parent) et montent le MÊME sous-arbre (CGROUP_DELEGUE) — le remède
    structurel du constat runner (ancêtre commun chowné 1000)."""
    for nom in ("docker-compose.egress.yml", "docker-compose.agent.yml"):
        texte = (ROOT / nom).read_text(encoding="utf-8")
        assert re.search(r"cgroup_parent:\s*\$\{CGROUP_PARENT:-opencode-agent\.slice\}", texte), (
            f"{nom} : cgroup_parent absent — le conteneur vivrait hors du sous-arbre délégué "
            "(constat runner : attach EACCES)"
        )
        assert "${CGROUP_DELEGUE:-/sys/fs/cgroup/opencode-agent.slice}:/sys/fs/cgroup:rw" in texte, (
            f"{nom} : le montage CGROUP_DELEGUE n'est pas aligné sur cgroup_parent"
        )
        # L'opt-out n'est jamais POSÉ (les citations dans les commentaires de refus
        # sont légitimes) : seule une affectation d'environnement compte.
        assert 'PIPELINE_CGROUP_REQUIRED: "false"' not in texte


def test_compose_dureur_intacte():
    """Le correctif ne touche pas au durcissement : read_only/cap_drop/pids_limit
    restent sur les deux services qui exécutent des commandes."""
    for nom in ("docker-compose.egress.yml", "docker-compose.agent.yml"):
        texte = (ROOT / nom).read_text(encoding="utf-8")
        assert "read_only: true" in texte and "cap_drop: [ALL]" in texte and "pids_limit: 1024" in texte
        assert "no-new-privileges:true" in texte


def test_workflow_ne_pose_jamais_l_optout_et_prouve_l_attach():
    """L'étape de préparation active les contrôleurs à la racine ET dans le
    sous-arbre, l'étape de preuve lance un VRAI attach dans le conteneur, et
    PIPELINE_CGROUP_REQUIRED=false n'est jamais posé nulle part (hors
    citations/commentaires)."""
    texte = (ROOT / ".github/workflows/pipeline.yml").read_text(encoding="utf-8")
    # Hors commentaires : aucune affectation de l'opt-out dans le workflow.
    code = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED=false" not in code
    assert "sudo tee /sys/fs/cgroup/cgroup.subtree_control" in texte
    assert "sudo tee /sys/fs/cgroup/opencodeagent.slice/cgroup.subtree_control" in texte, (
        "les contrôleurs ne sont activés qu'à la racine : la distribution ne descend "
        "que d'un niveau par génération (lot 112)"
    )
    assert "sudo chown -R 1000:1000 /sys/fs/cgroup/opencodeagent.slice" in texte
    assert "Preuve de l'attach cgroup réel" in texte
    assert "cgroups.readiness()" in texte, "la preuve doit exécuter la MÊME sonde que le précontrôle"
    # Lot 117 (fusion, fermeture prouvée au lot 116) : le nom de slice est
    # SANS TIRET — systemd lit le tiret comme une HIÉRARCHIE (le conteneur
    # vivait dans /opencode.slice/opencode-agent.slice/docker-<id>.scope
    # alors que le répertoire chowné était /sys/fs/cgroup/opencode-agent.slice :
    # un AUTRE cgroup, ancêtre commun racine → EACCES). Le job déclare la
    # surcharge compose lui-même (CGROUP_PARENT/CGROUP_DELEGUE sans tiret).
    assert "CGROUP_PARENT: opencodeagent.slice" in texte
    assert "CGROUP_DELEGUE: /sys/fs/cgroup/opencodeagent.slice" in texte


def test_makefile_cgroup_setup_active_les_controleurs_des_deux_niveaux():
    """La cible hôte (lot 98) fait le geste complet : slice, contrôleurs racine
    ET sous-arbre, chown 1000 — c'est elle que nomment les messages."""
    texte = (ROOT / "Makefile").read_text(encoding="utf-8")
    lignes = texte.splitlines()
    debut = next(i for i, ligne in enumerate(lignes) if ligne.startswith("cgroup-setup:"))
    fin = debut + 1
    while fin < len(lignes) and lignes[fin].startswith("\t"):
        fin += 1
    recette = "\n".join(lignes[debut + 1:fin])   # la recette SEULE (moule lot 98)
    assert "opencode-agent.slice" in recette
    assert "$$root/cgroup.subtree_control" in recette
    assert "$$delegue/cgroup.subtree_control" in recette, (
        "les contrôleurs ne sont activés que côté racine : le sous-arbre doit les "
        "re-distribuer (règle « pas de processus dans un groupe interne »)"
    )
    assert "sudo chown -R 1000:1000" in recette
    # Deux refus fail-closed depuis le lot 115 : garde cgroup v1 (lot 98) +
    # possession du sous-arbre après chown (lot 115).
    assert recette.count("exit 1") == 2
