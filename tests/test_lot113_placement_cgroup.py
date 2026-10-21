"""Lot 113 — le placement du conteneur dans le sous-arbre est PROUVÉ, pas présumé.

Constat (runner GitHub, deuxième cycle réel) : la preuve du lot 112 a fermé le
run — « Error: Attach cgroup impossible dans les conditions du conteneur »,
détail « attach refusé sous /sys/fs/cgroup (PermissionError: [Errno 13]
Permission denied) : créer le sous-groupe réussit mais le noyau refuse d'y
déplacer un pid » — ALORS que le montage pointait le bon sous-arbre chowné
1000 (le mkdir le prouvait) et que cgroup_parent: opencode-agent.slice était
déclaré. Doc noyau (cgroup-v2, « Delegation Containment ») : migrer un pid
exige l'écriture sur cgroup.procs de la DESTINATION et de l'ANCIÊTRE COMMUN
source/destination (la SOURCE n'est jamais vérifiée) ; une restriction
d'espace de noms donne ENOENT. L'errno EACCES avec une destination à nous
désigne donc un ancêtre commun ENCORE root : le scope du conteneur n'était
PAS dans le sous-arbre — cgroup_parent n'a pas pris effet pour ce conteneur,
et le lot 112 ne VÉRIFIAIT rien de tout cela.

Correctifs verrouillés ici (tous hermétiques : racine cgroup factice dans un
répertoire temporaire, AUCUNE dépendance à root, docker, sudo ni cgroup réel) :
  1. cgroups.cgroup_soi() lit /proc/self/cgroup (ligne « 0::/… », injectable)
     et le WARNING d'attach() comme le détail d'échec de readiness() affichent
     la résidence LUE contre la résidence attendue, nomment « cgroup_parent
     non appliqué » et le remède d'infrastructure (cgroup-parent dans
     /etc/docker/daemon.json) ; CgroupRequiredError (procgroup) porte la
     vérification de résidence (cat /proc/self/cgroup) ;
  2. le workflow place le DÉMON lui-même (daemon.json cgroup-parent + restart),
     matérialise la slice (systemctl start) PUIS re-chowne, et la preuve
     VERROUILLE trois maillons : alignement résolu par compose (docker compose
     config --profile run --format json, stdlib), placement RÉEL (/proc/self/cgroup, uid du
     montage, ECHEC PLACEMENT exit 3 AVANT la sonde), puis cgroups.readiness()
     — diagnostics du constat conservés, opt-out toujours interdit ;
  3. les compose gardent le contrat lot 112 (cgroup: host + cgroup_parent des
     deux services, montage aligné) — le lot 113 ajoute des ceintures, il ne
     retire rien ;
  4. make cgroup-setup matérialise la slice avant le chown final et affiche la
     vérification de placement.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import pytest

from opencode_pipeline import cgroups, procgroup
from opencode_pipeline.procgroup import CgroupRequiredError

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pipeline.yml"
MAKEFILE = ROOT / "Makefile"


def racine_factice(tmp_path: Path) -> Path:
    racine = tmp_path / "delegue"
    racine.mkdir()
    (racine / "cgroup.controllers").write_text("cpu memory pids\n")
    return racine


# --- 1. cgroup_soi() : la résidence LUE, jamais muette -------------------------------


def test_cgroup_soi_parse_la_ligne_v2():
    """La ligne « 0::/chemin » est extraite ; sans elle, « (illisible) » —
    jamais de plantage ni de chaîne vide muette."""
    assert cgroups.cgroup_soi("12:pids:/foo\n0::/opencode-agent.slice/docker-x.scope\n") == (
        "/opencode-agent.slice/docker-x.scope"
    )
    assert cgroups.cgroup_soi("0::/\n") == "/"
    assert cgroups.cgroup_soi("12:pids:/seule-ligne\n") == "(illisible)"


def test_readiness_ko_detail_porte_la_residence_lue_et_le_remede(tmp_path):
    """LE constat lot 113 : mkdir OK + attach EACCES → le détail affiche la
    résidence LUE (cgroup_soi), la résidence attendue, nomme cgroup_parent non
    appliqué et le remède daemon.json — l'opérateur VÉRIFIE au lieu de débattre."""
    racine = racine_factice(tmp_path)

    def attach_refuse(self, pid: int) -> bool:
        self.attach_error = "PermissionError: [Errno 13] Permission denied"
        return False

    monkey = pytest.MonkeyPatch()
    monkey.setattr(cgroups.RunCgroup, "attach", attach_refuse)
    monkey.setattr(cgroups, "cgroup_soi", lambda texte=None: "/system.slice/docker-mort.scope")
    try:
        pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    finally:
        monkey.undo()
    assert not pret
    # Contrats lot 112 conservés :
    assert "attach refusé sous" in detail and "ancêtre commun" in detail
    assert "cgroup_parent" in detail and "PIPELINE_CGROUP_REQUIRED=false" in detail
    # Nouveautés lot 113 :
    assert "0::/system.slice/docker-mort.scope" in detail
    assert ".../opencode-agent.slice/..." in detail
    assert "daemon.json" in detail and "cgroup-parent" in detail
    assert "/proc/self/cgroup" in detail
    # Zéro résidu (contrat lot 112 inchangé).
    assert [p.name for p in racine.iterdir()] == ["cgroup.controllers"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root contourne chmod 555 : test sans objet (lancer en utilisateur normal)")
def test_attach_warning_porte_la_residence_lue(tmp_path, caplog):
    """Le WARNING d'attach (lot 112) gagne la résidence LUE + le remède (lot 113)."""
    groupe = tmp_path / "opencode-pipeline.4242.113"
    groupe.mkdir()
    groupe.chmod(0o555)
    try:
        with caplog.at_level(logging.WARNING, logger="opencode_pipeline.cgroups"):
            ok = cgroups.RunCgroup(groupe).attach(4242)
    finally:
        groupe.chmod(0o755)
    assert ok is False
    assert any(
        r.levelno == logging.WARNING
        and "errno=13" in r.message
        and "/proc/self/cgroup" in r.message
        and "daemon.json" in r.message
        for r in caplog.records
    ), caplog.text


def test_cgroup_required_error_nomme_la_verification_de_residence(monkeypatch):
    """Le message CgroupRequiredError (lot 112 : cause + remède) gagne la
    vérification de résidence et le remède daemon.json (lot 113)."""
    monkeypatch.delenv("PIPELINE_CGROUP_REQUIRED", raising=False)

    class _MauvaisAttach(cgroups.RunCgroup):
        def attach(self, pid: int) -> bool:
            self.attach_error = "PermissionError: [Errno 13] Permission denied"
            return False

        def kill_and_clean(self) -> int:
            return 0

    mauvais = _MauvaisAttach(Path("/x/opencode-pipeline.113.1"))
    monkeypatch.setattr(procgroup.cgroups, "create_run_cgroup", lambda *a, **k: mauvais)
    with pytest.raises(CgroupRequiredError) as exc:
        procgroup.run_in_process_group(["sleep", "30"], require_cgroup=True, capture_output=True)
    message = str(exc.value)
    assert "attach cgroup impossible" in message                       # contrat lot 112
    assert "RÉSIDER dans le sous-arbre" in message                     # contrat lot 112
    assert "cat /proc/self/cgroup" in message                          # lot 113
    assert "daemon.json" in message and "cgroup-parent" in message     # lot 113
    assert "PIPELINE_CGROUP_REQUIRED=false" in message                 # les deux issues


def test_readiness_pret_detail_inchange(tmp_path):
    """Le détail de succès reste celui du lot 112 (attach vérifié ... opérationnel)
    — le lot 113 n'enrichit que les échecs."""
    racine = racine_factice(tmp_path)
    pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
    assert pret
    assert "attach vérifié" in detail and "opérationnel" in detail


# --- 2. Le workflow : placement du démon, matérialisation, preuve à trois maillons ---


def test_workflow_le_demon_place_lui_meme_les_conteneurs():
    """daemon.json cgroup-parent (fusion JSON stdlib) + redémarrage docker : le
    démon place tous les conteneurs dans le sous-arbre, indépendamment de
    cgroup_parent — l'infrastructure tient SANS le support compose."""
    texte = WORKFLOW.read_text(encoding="utf-8")
    assert "/etc/docker/daemon.json" in texte
    assert "cgroup-parent" in texte and "opencodeagent.slice" in texte
    assert "json" in texte and "pathlib" in texte  # fusion stdlib, pas de YAML tiers
    assert "systemctl restart docker" in texte
    # Aucune dépendance tierce pour la fusion JSON.
    assert "import yaml" not in texte


def test_workflow_materiaise_la_slice_avec_un_gardien_puis_rechowne():
    """Lot 113 : le chown FINAL court après matérialisation — si systemd
    retouche la slice au premier scope créé dedans, l'état vu par l'attach
    reste garanti 1000:1000. Lot 115 : la matérialisation est DURABLE — un
    gardien (systemd-run --slice) peuple la slice pour tout le job et le chown
    est VÉRIFIÉ (stat lu en retour, refus fail-closed — cf.
    test_lot115_possession_cgroup). Lot 117 (fusion) : le gardien REMPLACE la
    matérialisation fragile (systemctl start) et la slice est SANS TIRET
    (surcharge job opencodeagent.slice) ; la préparation porte le chown
    initial ET le re-chown post-matérialisation (la preuve ré-affirme la
    possession avec $PARENT, maillon 1 bis)."""
    texte = WORKFLOW.read_text(encoding="utf-8")
    prep = texte[texte.index("Prépare le sous-arbre cgroup délégué"):]
    prep = prep[: prep.index("\n      - name:")]
    assert "systemd-run --unit=opencode-agent-keeper --slice=opencodeagent.slice" in prep
    assert "sudo systemctl start" not in prep, "le gardien remplace la matérialisation fragile"
    gardien = prep.index("systemd-run --unit=opencode-agent-keeper")
    chown_finaux = [m.start() for m in re.finditer(r"^          sudo chown -R 1000:1000 /sys/fs/cgroup/opencodeagent\.slice$", prep, re.M)]
    assert len(chown_finaux) == 2, (
        "deux chown -R de préparation : initial (contrôleurs posés) puis "
        "re-chown APRÈS matérialisation (lot 113) — la preuve ré-affirme la "
        "possession avec $PARENT (maillon 1 bis, lot 115/117)"
    )
    assert gardien < chown_finaux[-1], "le re-chown doit venir APRÈS la matérialisation (gardien)"


def test_workflow_prouve_l_alignement_resolu_avant_la_sonde():
    """Maillon 1 : cgroup_parent et montage CGROUP_DELEGUE RÉSOLUS par compose
    (docker compose --profile run config --format json, stdlib — le profil est
    activé depuis le lot 114, cf. tests/test_lot114_preuve_profile_run.py)
    sont comparés AVANT de lancer le conteneur de sonde — une divergence est
    refusée avec les deux valeurs."""
    texte = WORKFLOW.read_text(encoding="utf-8")
    alignement = texte.index("docker compose -f docker-compose.egress.yml --profile run config --format json")
    sonde = texte.index("run --rm --no-deps")
    assert alignement < sonde, "l'alignement résolu doit être vérifié AVANT le conteneur de sonde"
    assert "ne désignent PAS le MÊME sous-arbre" in texte
    assert "::error::cgroup_parent" in texte
    assert "'cgroup_parent'" in texte and "'/sys/fs/cgroup'" in texte


def test_workflow_sonde_prouve_le_placement_avant_readiness():
    """Maillon 2 : la sonde affiche /proc/self/cgroup et l'uid du montage, refuse
    en « ECHEC PLACEMENT » (exit 3) avec le remède AVANT d'exécuter readiness()
    — plus jamais un « attach refusé » muet sur sa cause."""
    texte = WORKFLOW.read_text(encoding="utf-8")
    placement = texte.index("/proc/self/cgroup")
    echec = texte.index("ECHEC PLACEMENT")
    possession = texte.index("cgroups.possession_montage(")
    readiness = texte.index("cgroups.readiness()")
    assert placement < echec < possession < readiness, (
        "ordre des maillons : placement PROUVÉ avant la possession (lot 115) "
        "avant la sonde readiness() — lot 117 : verdicts par maillon (3 → 4 → 1)"
    )
    assert "raise SystemExit(3)" in texte
    # Le remède du placement vit dans l'ANNOTATION du maillon (code 3) —
    # daemon.json nommé, commande pilote copiable (lot 113, forme lot 117).
    branche = texte.split("PLACEMENT REFUSÉ (code 3)")[1].split("exit 1")[0]
    assert "cgroup-parent" in branche and "daemon.json" in branche, (
        "l'annotation du placement nomme le remède (daemon.json, lot 113)"
    )


def test_workflow_diagnostics_du_constat_conserves_et_optout_interdit():
    """Les trois diagnostics exigés par le constat restent dans le message
    d'erreur, et l'opt-out n'est toujours jamais posé."""
    texte = WORKFLOW.read_text(encoding="utf-8")
    assert "Attach cgroup impossible dans les conditions du conteneur" in texte
    assert "docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'" in texte
    assert "CGROUP_DELEGUE désignent le MÊME sous-arbre" in texte
    assert "cat /proc/1/cgroup" in texte and ".../opencodeagent.slice/..." in texte
    code = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED=false" not in code
    # Contrats lot 112 conservés : contrôleurs aux deux niveaux + chown + sonde réelle.
    assert "sudo tee /sys/fs/cgroup/cgroup.subtree_control" in texte
    assert "sudo tee /sys/fs/cgroup/opencodeagent.slice/cgroup.subtree_control" in texte
    assert "Preuve de l'attach cgroup réel" in texte


# --- 3. Les compose gardent le contrat lot 112 (aucune régression) -------------------


def test_compose_contrat_lot112_intact():
    """cgroup: host + cgroup_parent + montage aligné sur les DEUX services —
    le lot 113 ajoute des ceintures côté workflow/hôte, il ne touche pas ici."""
    for nom in ("docker-compose.egress.yml", "docker-compose.agent.yml"):
        texte = (ROOT / nom).read_text(encoding="utf-8")
        assert "cgroup: host" in texte, f"{nom} : cgroupns=host requis (sinon ENOENT à la migration)"
        assert re.search(r"cgroup_parent:\s*\$\{CGROUP_PARENT:-opencode-agent\.slice\}", texte)
        assert "${CGROUP_DELEGUE:-/sys/fs/cgroup/opencode-agent.slice}:/sys/fs/cgroup:rw" in texte
        assert 'PIPELINE_CGROUP_REQUIRED: "false"' not in texte


# --- 4. make cgroup-setup : matérialisation + re-chown + placement -------------------


def test_makefile_materiaise_rechowne_verifie_et_nomme_le_placement():
    """La cible hôte fait le geste complet : matérialisation DURABLE (gardien
    lot 115) AVANT le chown, VÉRIFICATION fail-closed de la possession (stat
    lu en retour, refus nommé), echo placement (cat /proc/self/cgroup +
    daemon.json)."""
    texte = MAKEFILE.read_text(encoding="utf-8")
    lignes = texte.splitlines()
    debut = next(i for i, ligne in enumerate(lignes) if ligne.startswith("cgroup-setup:"))
    fin = debut + 1
    while fin < len(lignes) and lignes[fin].startswith("\t"):
        fin += 1
    recette = "\n".join(lignes[debut + 1:fin])
    assert "systemd-run --unit=opencode-agent-keeper" in recette
    assert "sudo systemctl start" not in recette, "matérialisation fragile remplacée (lot 115)"
    chowns = [m.start() for m in re.finditer(r"sudo chown -R 1000:1000", recette)]
    assert len(chowns) >= 1
    assert recette.index("systemd-run --unit=opencode-agent-keeper") < chowns[-1], (
        "le chown final doit suivre la matérialisation (gardien, lot 115)"
    )
    assert "cat /proc/self/cgroup" in recette and "daemon.json" in recette
    assert recette.count("exit 1") == 2   # garde cgroup v1 (lot 98) + possession (lot 115)
