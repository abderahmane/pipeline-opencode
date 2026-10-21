#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 113 : le placement du conteneur dans le
sous-arbre est PROUVÉ, pas présumé) — état lot 112.

DÉFAUT (constat opérateur — runner GitHub, deuxième cycle réel : l'étape
« Preuve de l'attach cgroup réel » du lot 112 ferme le run, « Error: Attach
cgroup impossible dans les conditions du conteneur », détail « attach refusé
sous /sys/fs/cgroup (PermissionError: [Errno 13] Permission denied) : créer le
sous-groupe réussit mais le noyau refuse d'y déplacer un pid ») : la preuve a
fait son métier (échec AVANT de toucher à une issue) mais sur un défaut
DIFFÉRENT du premier — le montage pointait le bon sous-arbre chowné 1000 (le
mkdir le prouvait) et cgroup_parent: opencode-agent.slice était déclaré. Doc
noyau (cgroup-v2 « Delegation Containment ») : migrer un pid exige l'écriture
sur cgroup.procs de la DESTINATION et de l'ANCIÊTRE COMMUN source/destination
(la SOURCE n'est jamais vérifiée) ; une restriction d'espace de noms donne
ENOENT. L'errno EACCES avec une destination à nous désigne donc un ancêtre
commun ENCORE root : le scope du conteneur n'était PAS dans le sous-arbre —
cgroup_parent n'a pas pris effet pour ce conteneur, et le lot 112 ne
VÉRIFIAIT rien de tout cela.

Fermeture (lot 113) : le démon place lui-même tous les conteneurs dans le
sous-arbre (cgroup-parent dans /etc/docker/daemon.json + redémarrage docker),
la slice est matérialisée PUIS re-chownée (depuis le lot 115 : matérialisation
DURABLE par un gardien systemd-run --slice + vérification de possession par
stat — le réalignement du présent repro suit ce contrat), la preuve
verrouille trois maillons (alignement résolu par compose via
`docker compose config --format json` stdlib ; placement RÉEL —
/proc/self/cgroup doit montrer 0::/opencode-agent.slice/..., uid du montage
affiché, ECHEC PLACEMENT exit 3 AVANT la sonde ; puis cgroups.readiness()),
et les messages (attach WARNING, détail readiness, CgroupRequiredError)
portent la résidence LUE (cgroups.cgroup_soi) contre la résidence attendue
avec le remède daemon.json. L'invariant est intact : confinement obligatoire,
échec fermé, PIPELINE_CGROUP_REQUIRED=true par défaut, aucun opt-out
silencieux.

Prouve les 5 manques de l'état lot 112 (le mécanisme testé est TOUJOURS
importé POUR DE VRAI du dépôt pointé — aucune copie) :
  1. SONDE-SANS-PLACEMENT — la preuve exécute readiness() sans jamais
     afficher ni vérifier /proc/self/cgroup : si le conteneur est hors du
     sous-arbre, l'échec reste « attach refusé » sans preuve du pourquoi.
  2. ALIGNEMENT-INVÉRIFIABLE — le workflow ne résout ni ne compare JAMAIS
     cgroup_parent et le montage CGROUP_DELEGUE (docker compose config) : une
     divergence (variable .env, faute de frappe) passe inaperçue jusqu'à
     l'EACCES.
  3. PLACEMENT-NON-GARANTI — rien ne garantit le placement si le moteur
     ignore cgroup_parent : pas de filet daemon.json (cgroup-parent) dans la
     préparation, l'infrastructure repose sur une seule couche non vérifiée.
  4. CHOWN-AVANT-MATÉRIALISATION — le chown ne court qu'UNE fois, AVANT toute
     matérialisation de la slice (aucun systemctl start, aucun re-chown) : si
     systemd retouche la slice au premier scope créé dedans, rien ne le
     rétablit (workflow ET make cgroup-setup).
  5. REMÈDE-SANS-GESTE — les messages (readiness, CgroupRequiredError) ne
     disent pas COMMENT VÉRIFIER la résidence (cat /proc/self/cgroup →
     .../opencode-agent.slice/...) ni le remède daemon.json : une hypothèse,
     pas un geste.

Exécution : python3 scripts/repro_lot113_placement_cgroup.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            112), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + mécanismes réels (sonde readiness sur une racine
cgroup factice dans un répertoire temporaire, messages réels) — AUCUNE
dépendance à root, docker, sudo ni à un cgroup réel. Aucun réseau.
"""
from __future__ import annotations

import contextlib
import importlib
import inspect
import os
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

sys.path.insert(0, str(RACINE))

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


def main() -> int:
    # Import POUR DE VRAI des mécanismes du dépôt pointé (aucune copie).
    cgroups = importlib.import_module("opencode_pipeline.cgroups")
    procgroup = importlib.import_module("opencode_pipeline.procgroup")

    workflow = lire(".github/workflows/pipeline.yml")
    makefile = lire("Makefile")

    # 1. SONDE-SANS-PLACEMENT ----------------------------------------------
    # Le bloc de la preuve : entre l'appel readiness() et le début du conteneur,
    # aucune référence à /proc/self/cgroup (le placement n'est ni affiché ni vérifié).
    bloc_preuve = workflow.split("Preuve de l'attach cgroup réel")[-1]
    sonde_sans_placement = "/proc/self/cgroup" not in bloc_preuve or "ECHEC PLACEMENT" not in bloc_preuve
    constat(
        "SONDE-SANS-PLACEMENT",
        sonde_sans_placement,
        "la preuve exécute cgroups.readiness() sans jamais afficher/vérifier "
        "/proc/self/cgroup : un conteneur hors du sous-arbre produit un « attach "
        "refusé » muet sur sa cause (constat réel : mkdir OK, EACCES, aucune "
        "preuve du placement)",
    )

    # 2. ALIGNEMENT-INVÉRIFIABLE -------------------------------------------
    aligne_invérifiable = "config --format json" not in workflow or "ne désignent PAS le MÊME sous-arbre" not in workflow
    constat(
        "ALIGNEMENT-INVÉRIFIABLE",
        aligne_invérifiable,
        "le workflow ne résout ni ne compare cgroup_parent et le montage "
        "CGROUP_DELEGUE (docker compose config) : une divergence (variable .env, "
        "faute de frappe) n'est détectée nulle part avant l'EACCES",
    )

    # 3. PLACEMENT-NON-GARANTI ---------------------------------------------
    sans_filet_demon = "/etc/docker/daemon.json" not in workflow or "cgroup-parent" not in workflow
    constat(
        "PLACEMENT-NON-GARANTI",
        sans_filet_demon,
        "rien ne garantit le placement si le moteur ignore cgroup_parent : pas "
        "de cgroup-parent dans /etc/docker/daemon.json dans la préparation — le "
        "filet repose sur une seule couche déclarative non vérifiée",
    )

    # 4. CHOWN-AVANT-MATÉRIALISATION ---------------------------------------
    # (Réaligné lot 115 : la matérialisation fragile « systemctl start » sur
    # une slice est REMPLACÉE par le gardien durable systemd-run --slice —
    # cf. repro_lot115 — le chown court toujours APRÈS matérialisation et est
    # maintenant VÉRIFIÉ par lecture.)
    dans_recette = False
    recette = ""
    for ligne in makefile.splitlines():
        if not dans_recette and ligne.startswith("cgroup-setup:"):
            dans_recette = True
            continue
        if dans_recette:
            if not ligne.startswith("\t"):
                break
            recette += ligne + "\n"
    materia_absente = (
        "systemd-run --unit=opencode-agent-keeper" not in workflow
        or "systemd-run --unit=opencode-agent-keeper" not in recette
        or "sudo stat -c %u" not in recette
    )
    constat(
        "CHOWN-AVANT-MATÉRIALISATION",
        materia_absente,
        "le chown ne court qu'avant toute matérialisation de la slice (aucun "
        "gardien systemd-run --slice dans le workflow ni make cgroup-setup, "
        "aucune vérification de possession par stat) : si systemd retouche la "
        "slice au premier scope créé dedans, rien ne rétablit l'état vu par "
        "l'attach (workflow ET make cgroup-setup)",
    )

    # 5. REMÈDE-SANS-GESTE ---------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        racine = Path(tmp) / "delegue"
        racine.mkdir()
        (racine / "cgroup.controllers").write_text("cpu memory pids\n")

        def attach_refuse(self: cgroups.RunCgroup, pid: int) -> bool:
            self.attach_error = "PermissionError: [Errno 13] Permission denied"
            return False

        sauve_attach = cgroups.RunCgroup.attach
        cgroups.RunCgroup.attach = attach_refuse
        try:
            pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
        finally:
            cgroups.RunCgroup.attach = sauve_attach

    remede_muette = (
        not hasattr(cgroups, "cgroup_soi")
        or "/proc/self/cgroup" not in detail
        or "daemon.json" not in detail
    )
    if not remede_muette:
        # Le message CgroupRequiredError réel (attach refusé après Popen).
        class _Mauvais(cgroups.RunCgroup):
            def attach(self, pid: int) -> bool:
                self.attach_error = "PermissionError: [Errno 13] Permission denied"
                return False

            def kill_and_clean(self) -> int:
                return 0

        mauvais = _Mauvais(Path("/x/opencode-pipeline.repro"))
        sauve_create = procgroup.cgroups.create_run_cgroup
        procgroup.cgroups.create_run_cgroup = lambda *a, **k: mauvais
        try:
            with contextlib.suppress(Exception):
                procgroup.run_in_process_group(["sleep", "30"], require_cgroup=True, capture_output=True)
        finally:
            procgroup.cgroups.create_run_cgroup = sauve_create
        # Le message est porté par l'exception ; on vérifie son CONSTRUISANT
        # (le littéral du site d'appel) dans le module réel :
        source = inspect.getsource(procgroup)
        remede_muette = "cat /proc/self/cgroup" not in source or "daemon.json" not in source
    constat(
        "REMÈDE-SANS-GESTE",
        remede_muette,
        f"les messages n'enseignent pas le geste : readiness → « {detail[:100]}… » "
        "— ni la résidence à vérifier (cat /proc/self/cgroup → "
        ".../opencode-agent.slice/...) ni le remède d'infrastructure "
        "(cgroup-parent dans /etc/docker/daemon.json)",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())
