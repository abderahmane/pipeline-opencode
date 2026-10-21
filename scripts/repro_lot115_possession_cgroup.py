#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 115 : la possession du sous-arbre cgroup est
ré-affirmée, vérifiée et refusée au bon endroit) — état lot 114.

DÉFAUT (constat opérateur — runner GitHub, troisième cycle réel, pipeline #14 :
« Preuve de l'attach cgroup réel (conditions conteneur, lot 113) : Process
completed with exit code 1 » avec l'annotation « Attach cgroup impossible dans
les conditions du conteneur — le filet ne peut pas être posé, le run est
refusé (bloquant sécurité n°4) ») : le lot 114 a refermé le KeyError brut (la
preuve atteint ses diagnostics) mais le message « ::error:: » de l'étape de
preuve était STATIQUE — IDENTIQUE pour l'exit 3 (PLACEMENT) et l'exit 1
(ATTACH/possession) — l'annotation seule ne dit pas QUEL maillon a refusé.
Deux maillons n'étaient pas garantis : le chown posé en préparation pouvait
être perdu avant la sonde (~15 min de build : systemd matérialise la slice au
PREMIER scope créé dedans et peut recycler une slice redevenue vide —
« systemctl start » sur une slice n'est pas une matérialisation durable), et
la propriété du montage n'était qu'AFFICHÉE par la sonde du workflow, jamais
REFUSÉE (un ancêtre commun non possédé refuse la migration, EACCES garanti).

Fermeture (lot 115) : gardien opencode-agent-keeper (systemd-run --slice) pour
une matérialisation DURABLE, chown + VÉRIFICATION fail-closed à la préparation,
maillon 1 bis (ré-affirmation du chown + lecture stat) juste avant la sonde,
possession_montage() REFUSE un montage non possédé dans le conteneur (exit 4
nommé), message « ::error:: » PAR MAILLON (PLACEMENT 3 / POSSESSION 4 /
ATTACH 1 / code inattendu = infrastructure), détails readiness()/attach()
portant la possession constatée, make cgroup-setup fait le même geste.
L'invariant est intact : filet obligatoire, échec fermé,
PIPELINE_CGROUP_REQUIRED=true par défaut, aucun opt-out silencieux.

Prouve les 5 manques de l'état lot 114 (le mécanisme testé est TOUJOURS lu
POUR DE VRAI du dépôt pointé) :
  1. MESSAGE-STATIQUE-INDISTINCTE — le refus de la preuve émet le MÊME
     « ::error:: » pour l'exit 3 et l'exit 1 : aucune branche par maillon
     (aucun « case » sur le code de sortie).
  2. MONTAGE-AFFICHE-PAS-REFUSE — le bloc embarqué affiche « propriété du
     montage » mais n'appelle jamais possession_montage() et ne sort jamais
     en exit 4 : un montage root-owned passe la sonde jusqu'à l'attach.
  3. CHOWN-PERDU-ENTRE-PREP-ET-SONDE — l'étape de preuve ne ré-affirme JAMAIS
     le chown ni ne lit la possession (stat) avant la sonde : ~15 min de
     build entre le chown et l'attach, sans garantie.
  4. MATERIALIZATION-FRAGILE — la préparation « matérialise » la slice par
     « systemctl start » (sans gardien) : systemd peut recycler une slice
     redevenue vide et le chown posé à ce moment n'est pas durable.
  5. DETAIL-SANS-POSSESSION — les détails d'échec de readiness()/attach()
     n'affichent pas la possession constatée du montage.

Exécution : python3 scripts/repro_lot115_possession_cgroup.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            114), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule — AUCUNE dépendance à root, docker, sudo, cgroup
réel ni réseau.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


def pas(workflow: str, prefixe_nom: str) -> str:
    debut = workflow.index(prefixe_nom)
    fin = workflow.find("\n      - name:", debut)
    return workflow[debut: fin if fin > 0 else len(workflow)]


def main() -> int:
    workflow = lire(".github/workflows/pipeline.yml")
    cgroups_py = lire("opencode_pipeline/cgroups.py")
    makefile = lire("Makefile")
    preuve = pas(workflow, "Preuve de l'attach cgroup réel")
    prep = pas(workflow, "Prépare le sous-arbre cgroup délégué")

    # 1. MESSAGE-STATIQUE-INDISTINCTE ----------------------------------------
    statique = (
        "Détail au-dessus (« cgroup du conteneur : 0::... », propriété du montage, "
        "« attach refusé sous ... »)"
    )
    constat(
        "MESSAGE-STATIQUE-INDISTINCTE",
        statique in preuve and 'case "$code" in' not in preuve,
        "le refus de la preuve émet le MÊME « ::error:: » pour l'exit 3 "
        "(PLACEMENT) et l'exit 1 (ATTACH/possession) : l'annotation seule ne "
        "dit pas QUEL maillon a refusé (constat pipeline #14) — aucune "
        "branche par maillon (case sur le code de sortie)",
    )

    # 2. MONTAGE-AFFICHE-PAS-REFUSE --------------------------------------------
    constat(
        "MONTAGE-AFFICHE-PAS-REFUSE",
        "propriété du montage" in preuve and "possession_montage" not in preuve,
        "la sonde du workflow AFFICHE « propriété du montage » mais ne "
        "l'applique pas : pas d'appel à cgroups.possession_montage() ni "
        "d'exit 4 nommé — un montage non possédé (chown perdu) passe la "
        "sonde jusqu'à l'attach, refusé plus loin (EACCES)",
    )

    # 3. CHOWN-PERDU-ENTRE-PREP-ET-SONDE -----------------------------------------
    reaffirme = 'sudo chown 1000:1000 "/sys/fs/cgroup/$PARENT"' in preuve and 'sudo stat -c %u "/sys/fs/cgroup/$PARENT' in preuve
    constat(
        "CHOWN-PERDU-ENTRE-PREP-ET-SONDE",
        not reaffirme,
        "l'étape de preuve ne ré-affirme JAMAIS le chown et ne lit JAMAIS la "
        "possession (stat) avant la sonde : le chown de la préparation peut "
        "être perdu pendant le build (~15 min) et l'attach porte sur un "
        "ancêtre commun redevenu root",
    )

    # 4. MATERIALIZATION-FRAGILE ---------------------------------------------------
    fragile = "sudo systemctl start opencode-agent.slice" in prep and "systemd-run --unit=opencode-agent-keeper" not in prep
    gardien_make = "systemd-run --unit=opencode-agent-keeper" in makefile
    constat(
        "MATERIALIZATION-FRAGILE",
        fragile and not gardien_make,
        "la préparation « matérialise » la slice par « systemctl start » "
        "sans gardien : systemd matérialise la slice au PREMIER scope créé "
        "dedans et peut recycler une slice redevenue vide — le chown posé à "
        "ce moment n'est pas durable (make cgroup-setup sans gardien "
        "non plus)",
    )

    # 5. DETAIL-SANS-POSSESSION ------------------------------------------------------
    constat(
        "DETAIL-SANS-POSSESSION",
        "possession constatée du montage" not in cgroups_py,
        "les détails d'échec de readiness()/attach() n'affichent pas la "
        "possession constatée du montage (uid/gid/mode) : un « attach refusé » "
        "avec mkdir OK ne distingue pas un ancêtre commun non possédé d'un "
        "problème de placement",
    )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())
