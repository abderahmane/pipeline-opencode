#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 112 : l'attach cgroup est PROUVÉ, pas supposé)
— état lot 111.

DÉFAUT (constat opérateur — runner GitHub, premier cycle réel : la première
commande de l'agent atteint le lancement puis échoue à 0,0 s, «
CgroupRequiredError: attach cgroup impossible », exit_code=126) : le
sous-groupe est bien créé (mkdir OK) mais l'écriture du pid dans
cgroup.procs est refusée (EACCES). Cause : le conteneur du pipeline (uid
1000) vit dans le scope cgroup du démon Docker, HORS du sous-arbre délégué
monté comme /sys/fs/cgroup ; cgroup v2 exige l'écriture sur cgroup.procs de
l'ANCÊTRE COMMUN source/destination — ici la racine cgroup, propriété de
root. Le chown du sous-arbre ne suffit pas. Deux angles morts l'avaient
laissée passer : attach() journalisait en DEBUG (invisible dans les logs du
run) et readiness() ne sondait qu'un mkdir/rmdir — un faux « filet
opérationnel » —, pendant que le précontrôle mono-conteneur ne vérifiait le
cgroup NULLE PART.

Fermeture (lot 112) : attach() journalise en WARNING (chemin, pid,
errno/strerror) et mémorise la cause, portée par CgroupRequiredError avec la
remédiation (le processus du pipeline doit RÉSIDER dans le sous-arbre
délégué) ; readiness() fait un VRAI attach d'un enfant jetable (zéro résidu,
y compris en cas d'échec partiel) ; le précontrôle mono-conteneur gagne le
check critique check_cgroup_filet ; l'infrastructure fait vivre le conteneur
DANS le sous-arbre (cgroup_parent: opencode-agent.slice des deux compose,
montage CGROUP_DELEGUE aligné, contrôleurs activés à la racine ET dans le
sous-arbre, étape de preuve du workflow). L'invariant est intact :
confinement obligatoire, échec fermé, PIPELINE_CGROUP_REQUIRED=true par
défaut, aucun opt-out silencieux.

Prouve les 5 manques de l'état lot 111 (le mécanisme testé est TOUJOURS
importé POUR DE VRAI du dépôt pointé — aucune copie) :
  1. ATTACH-MUET — un attach refusé (EACCES simulé, chmod 555) ne produit
     AUCUN log WARNING : le constat était invisible dans les logs du run.
  2. CAUSE-PERDUE — CgroupRequiredError d'attach impossible ne porte ni la
     cause noyau ni la remédiation de résidence dans le sous-arbre.
  3. SONDE-COMPROMISE — readiness() répond « prêt » même quand l'attach est
     refusé : la sonde mkdir/rmdir ne teste pas la migration (le faux « filet
     opérationnel » du constat runner).
  4. PRÉCONTRÔLE-AVEUGLE — le mode mono-conteneur n'a AUCUN check cgroup au
     précontrôle (run_all_checks) : l'échec n'apparaissait qu'à la première
     commande de l'agent, après toucher au statut d'une issue.
  5. DÉLÉGATION-HORS-ARBRE — les compose ne font pas vivre le conteneur dans
     le sous-arbre (pas de cgroup_parent), le workflow n'active les
     contrôleurs que côté racine et ne prouve l'attach nulle part.

Exécution : python3 scripts/repro_lot112_attach_preuve.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot
            111), 0/5 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + mécanismes réels (attach sur une racine cgroup
factice dans un répertoire temporaire, messages réels de procgroup, check
réel du précontrôle) — AUCUNE dépendance à root ni à un cgroup réel (le cas
chmod 555 est sans objet sous root et y est honnêtement signalé). Aucun
docker, aucun sudo, aucun réseau.
"""
from __future__ import annotations

import importlib
import logging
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


def racine_factice(base: Path) -> Path:
    racine = base / "delegue"
    racine.mkdir(parents=True)
    (racine / "cgroup.controllers").write_text("cpu memory pids\n")
    return racine


def main() -> int:
    # Import POUR DE VRAI des mécanismes du dépôt pointé (aucune copie).
    cgroups = importlib.import_module("opencode_pipeline.cgroups")
    procgroup = importlib.import_module("opencode_pipeline.procgroup")
    config_check = importlib.import_module("opencode_pipeline.config_check")

    est_avant = not hasattr(config_check, "check_cgroup_filet")
    print(f"repro lot 112 — racine : {RACINE} (état {'AVANT = lot 111' if est_avant else 'APRÈS = lot 112'})\n")

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)

        # 1. ATTACH-MUET --------------------------------------------------------
        # Le cas chmod 555 est SANS OBJET sous root (root contourne les droits) :
        # signalé honnêtement, non compté comme défaut (le repro reste déterministe).
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            print("[INFO]   ATTACH-MUET : sans objet sous root (chmod contourne) — non compté")
        else:
            groupe = base / "opencode-pipeline.4242.1"
            groupe.mkdir()
            groupe.chmod(0o555)
            records: list[logging.LogRecord] = []

            class Capteur(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    records.append(record)

            capteur = Capteur(level=logging.DEBUG)
            logger = logging.getLogger("opencode_pipeline.cgroups")
            logger.addHandler(capteur)
            try:
                ok = cgroups.RunCgroup(groupe).attach(4242)
            finally:
                logger.removeHandler(capteur)
                groupe.chmod(0o755)
            warnings = [r for r in records if r.levelno >= logging.WARNING]
            constat(
                "ATTACH-MUET",
                ok is False and not warnings,
                "attach refusé (EACCES) : AUCUN log WARNING (DEBUG seulement) — "
                "le constat runner était invisible dans les logs du run",
            )

        # 2. CAUSE-PERDUE -------------------------------------------------------
        class _MauvaisAttach(cgroups.RunCgroup):
            def attach(self, pid: int) -> bool:
                # La cause réelle du constat (le repro la fournit au module APRÈS ;
                # sur l'état AVANT l'attribut existe mais n'est jamais lu).
                self.attach_error = "PermissionError: [Errno 13] Permission denied"
                return False

            def kill_and_clean(self) -> int:
                return 0

        sauve_create = procgroup.cgroups.create_run_cgroup
        procgroup.cgroups.create_run_cgroup = lambda *a, **k: _MauvaisAttach(base / "run")
        try:
            try:
                procgroup.run_in_process_group(["true"], require_cgroup=True, capture_output=True)
                message = "<aucune exception>"
            except Exception as exc:   # CgroupRequiredError attendu
                message = str(exc)
        finally:
            procgroup.cgroups.create_run_cgroup = sauve_create
        cause_perdue = not ("Errno 13" in message and "RÉSIDER dans le sous-arbre" in message)
        constat(
            "CAUSE-PERDUE",
            cause_perdue,
            f"CgroupRequiredError sans cause noyau ni remédiation de résidence : « {message[:160]} »",
        )

        # 3. SONDE-COMPROMISE ---------------------------------------------------
        # L'attach est REFUSÉ (méthode substituée sur la classe réelle) : une sonde
        # honnête doit répondre KO. L'ancienne (mkdir/rmdir) répond « prêt ».
        def attach_refuse(self: cgroups.RunCgroup, pid: int) -> bool:
            self.attach_error = "PermissionError: [Errno 13] Permission denied"
            return False

        racine = racine_factice(base / "sonde")
        sauve_attach = cgroups.RunCgroup.attach
        cgroups.RunCgroup.attach = attach_refuse
        try:
            pret, detail = cgroups.readiness({"PIPELINE_CGROUP_ROOT": str(racine)})
        finally:
            cgroups.RunCgroup.attach = sauve_attach
        constat(
            "SONDE-COMPROMISE",
            pret is True,
            f"attach refusé mais la sonde répond prêt=True : « {detail[:120]} » "
            "(le mkdir seul ne teste pas la migration — faux « filet opérationnel »)",
        )

        # 4. PRÉCONTRÔLE-AVEUGLE ------------------------------------------------
        aveugle = not hasattr(config_check, "check_cgroup_filet")
        if not aveugle:
            sauve_readiness = config_check.cgroups.readiness
            config_check.cgroups.readiness = lambda environ=None: (
                False, "attach refusé sous /sys/fs/cgroup (PermissionError: [Errno 13] Permission denied)")
            try:
                resultat = config_check.check_cgroup_filet()
            finally:
                config_check.cgroups.readiness = sauve_readiness
            aveugle = not (resultat.ok is False and resultat.critical is True)
        constat(
            "PRÉCONTRÔLE-AVEUGLE",
            aveugle,
            "le mode mono-conteneur n'a AUCUN check cgroup au précontrôle "
            "(run_all_checks) : l'échec n'apparaît qu'à la première commande de "
            "l'agent, après toucher au statut d'une issue",
        )

        # 5. DÉLÉGATION-HORS-ARBRE ---------------------------------------------
        egress = lire("docker-compose.egress.yml")
        agent = lire("docker-compose.agent.yml")
        workflow = lire(".github/workflows/pipeline.yml")
        hors_arbre = not (
            "cgroup_parent:" in egress and "cgroup_parent:" in agent
            and "${CGROUP_DELEGUE:-/sys/fs/cgroup/opencode-agent.slice}:/sys/fs/cgroup:rw" in egress
            and "${CGROUP_DELEGUE:-/sys/fs/cgroup/opencode-agent.slice}:/sys/fs/cgroup:rw" in agent
            and ("opencodeagent.slice/cgroup.subtree_control" in workflow  # lot 117 : slice SANS tiret (systemd fait du tiret une hiérarchie)
             or "opencode-agent.slice/cgroup.subtree_control" in workflow)  # états lots 112-115 (forme à tiret)
            and "cgroups.readiness()" in workflow
        )
        constat(
            "DÉLÉGATION-HORS-ARBRE",
            hors_arbre,
            "les compose ne font pas vivre le conteneur DANS le sous-arbre délégué "
            "(pas de cgroup_parent), le workflow n'active les contrôleurs que côté "
            "racine et ne prouve l'attach nulle part — l'ancêtre commun d'un attach "
            "reste la racine cgroup (root), le chown du sous-arbre ne suffit pas",
        )

    print(f"\n{len(DEFAUTS)}/5 défauts prouvés")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())
