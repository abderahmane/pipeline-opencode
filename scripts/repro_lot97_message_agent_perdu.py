#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 97, message du service agent perdu) — état lot 96.

Constat réel (run opérateur, issue #12, repo todo-backend) : en mode agent
(AGENT_RUNNER_URL posé, make run-agent), la première tâche meurt en 0,0 s sur
« [IA] Tâche en échec (tentative 1/2, exit_code=126) après 0.0s — extrait : »
SUIVI DE RIEN. Ni le log de la tâche, ni la console, ne disent POURQUOI.

Cause : le service agent renvoie HTTP 200 {returncode: 126, stderr: "<raison>"} —
la commande n'a jamais été lancée (ex. CgroupRequiredError : sous-arbre cgroup v2
délégué absent — échec fermé du lot 84). Le client (agent_runner.run_remote),
en mode fusion (stderr=STDOUT), écrit `stdout` du service dans le log puis
JETTE le champ `stderr` (condition « stderr is not subprocess.STDOUT ») : la
seule copie de la raison disparaît exactement là où l'opérateur la cherche.

Prouve les 4 manques de l'état lot 96, avec un VRAI service agent (le module de
l'arbre sondé, serveur HTTP réel sur 127.0.0.1) et le VRAI chemin du pipeline
(run_task → _run_ai → run_remote) :
  1. MUET — l'échec 126 laisse le fichier log de la tâche VIDE : la raison
     renvoyée par le service (création du sous-groupe cgroup refusée...) n'est
     écrite nulle part.
  2. EXTRAIT — l'extrait console de « Tâche en échec » (read_tail(...) du
     runner) est vide : le message d'erreur de log de l'opérateur se termine
     par « extrait : » et rien.
  3. SANTE — le contrat /health du service agent ne signale pas l'état du
     confinement cgroup : rien ne permet de détecter la délégation manquante
     AVANT un run (make check-agent compris).
  4. RESOLUTION — une commande RÉELLEMENT lancée (filet cgroup levé) ne peut
     même pas être résolue : child_environment (lot 73) retire PATH de
     l'enfant, l'exec d'un nom nu ne cherche que /bin:/usr/bin (os.defpath) et
     rate /usr/local/bin où l'image installe opencode et npm — le 127 qui
     attendait l'opérateur juste derrière le 126.

Non-régression mesurée dans la foulée : une commande qui TOURNE réellement
(le faux opencode du repro, service agent réel sans exigence cgroup) voit
toujours sa sortie arriver dans le log, avant comme après le lot.

Méthode : racine cgroup factice (sans cgroup.controllers) passée au service via
PIPELINE_CGROUP_ROOT — la création du sous-groupe y échoue exactement comme
quand la délégation hôte manque (CGROUP_DELEGUE, cf. docker-compose.agent.yml).
Le faux binaire `opencode` (shim POSIX qui affiche PING et sort 0) est créé par
le repro lui-même, en tête de PATH : le service agent transmet son environnement
au processus enfant (child_environment) — la non-régression de la phase 2 est
mesurée sur une commande qui TOURNE RÉELLEMENT, sans opencode réel, sans docker,
sans root ni réseau externe.

Exécution : python3 scripts/repro_lot97_message_agent_perdu.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/4 défauts prouvés — attendu 4/4 AVANT correctif, 0/4 APRÈS.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

# L'arbre sondé fournit TOUT le code (service agent + client) : lancé sur l'état
# AVANT (prev_lot97 = état lot 96), ce sont les modules d'alors qui s'exécutent.
sys.path.insert(0, str(RACINE))

from opencode_pipeline import agent_server, opencode_runner  # noqa: E402 (arbre sondé)

JETON = "j" * 40
PING = "PING-SORTIE-LOT97"

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


class Handler(agent_server._Handler):
    token = JETON


def demarre_serveur(racine_donnees: Path) -> tuple[object, threading.Thread]:
    Handler.root = racine_donnees   # comme main() : racine de travail du service
    serveur = agent_server.LimitedHTTPServer(("127.0.0.1", 0), Handler, (8, 5.0, 15.0, 10.0))
    thread = threading.Thread(target=serveur.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    os.environ["AGENT_RUNNER_URL"] = f"http://127.0.0.1:{serveur.server_port}"
    os.environ["AGENT_RUNNER_TOKEN"] = JETON
    return serveur, thread


def arrete_serveur(serveur: object, thread: threading.Thread) -> None:
    serveur.shutdown()  # type: ignore[attr-defined]
    serveur.server_close()  # type: ignore[attr-defined]
    thread.join(2)


def health() -> dict:
    requete = urllib.request.Request(
        os.environ["AGENT_RUNNER_URL"] + "/health", method="GET",
        headers={"Authorization": f"Bearer {os.environ['AGENT_RUNNER_TOKEN']}"},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(requete, timeout=10) as reponse:
        return json.loads(reponse.read().decode("utf-8"))


def lance_tache(dossier: Path, log: Path) -> tuple[int, str]:
    """Le VRAI chemin du pipeline : run_task (client distant) → service agent."""
    return opencode_runner.run_task(
        dossier, "Tâche de repro lot 97 (aucune action attendue)", "opencode/modele-repro",
        timeout=60, log_file=log, max_tries=1,
    )


def extrait_console(log: Path) -> str:
    """Exactement ce que le runner affiche après « extrait : »."""
    return opencode_runner.read_tail(log, 2048, marker=False)[-500:].strip()


def fabrique_shim_opencode(dossier: Path) -> Path:
    """Faux binaire `opencode` (shim POSIX) : affiche PING sur stdout et sort 0.

    La phase de non-régression mesure une commande qui TOURNE : le vrai chemin du
    pipeline invoque `opencode run ...` — le shim le remplace sur PATH pour que
    le repro reste autonome (aucun opencode réel, aucun réseau). Le service agent
    transmet son environnement à l'enfant (child_environment, lot 73) : le PATH
    du processus repro est celui que voit la commande."""
    dossier.mkdir(parents=True, exist_ok=True)
    shim = dossier / "opencode"
    shim.write_text(
        "#!/bin/sh\n"
        f'echo "{PING}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return dossier


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="repro-lot97-") as tmp:
        base = Path(tmp)
        donnees = base / "data"
        (donnees / "repo").mkdir(parents=True)
        cgroup_factice = base / "cgroup-delegue"   # PAS de cgroup.controllers : délégation absente
        cgroup_factice.mkdir()
        # Faux opencode en tête de PATH (shim créé par le repro, cf. fabrique_shim_opencode) :
        # la commande de la phase 2 tourne POUR DE VRAI sans opencode réel.
        chemin_original = os.environ.get("PATH", "")
        shim_dir = fabrique_shim_opencode(base / "shim")
        os.environ["PATH"] = f"{shim_dir}{os.pathsep}{chemin_original}" if chemin_original else str(shim_dir)

        # --- phase 1 : commande refusée (cgroup indisponible, exigence lot 84) ---
        os.environ["PIPELINE_CGROUP_ROOT"] = str(cgroup_factice)
        os.environ.pop("PIPELINE_CGROUP_REQUIRED", None)   # défaut true : exigé
        serveur, thread = demarre_serveur(donnees)
        try:
            etat = health()
            log_a = base / "run-refuse.log"
            code, _sortie = lance_tache(donnees / "repo", log_a)
            extrait = extrait_console(log_a)
            if code != 126:
                raise SystemExit(f"[repro] attendu exit 126 (commande refusée), obtenu {code} — constats invalides")
            contenu = log_a.read_text(encoding="utf-8")
            constat("MUET", code == 126 and contenu == "",
                    f"exit 126 en 0,0 s et log de la tâche VIDE ({len(contenu)} octet) : la raison du service "
                    "agent (cgroup délégué indisponible...) n'est écrite nulle part")
            constat("EXTRAIT", extrait == "",
                    "l'extrait console de « Tâche en échec » est vide : le log opérateur se termine par "
                    "« extrait : » sans aucune cause")
            champ = etat.get("cgroup")
            constat("SANTE", champ is None,
                    f"contrat /health silencieux sur le cgroup (protocol={etat.get('protocol')}) : la "
                    "délégation manquante est indétectable avant un run, make check-agent compris")
        finally:
            arrete_serveur(serveur, thread)

        # --- phase 2 : non-régression, une commande qui TOURNE voit sa sortie ---
        os.environ["PIPELINE_CGROUP_REQUIRED"] = "false"   # lancement réel sans filet (assumé, tracé)
        serveur, thread = demarre_serveur(donnees)
        try:
            log_b = base / "run-reel.log"
            code, sortie = lance_tache(donnees / "repo", log_b)
            if code == 0 and PING in log_b.read_text(encoding="utf-8"):
                print(f"[ok] non-régression : commande réelle exit 0, sortie {PING} bien dans le log "
                      "(inchangé avant/après le lot)")
                constat("RESOLUTION", False,
                        "l'enfant du service résout `opencode` sur le PATH du service (shim du repro) "
                        "et sa sortie atteint le log")
            elif code == 127:
                # L'état AVANT : PATH retiré à l'enfant (child_environment, lot 73) —
                # l'exec d'un nom nu ne cherche que /bin:/usr/bin (os.defpath) alors que
                # le PATH DU SERVICE porte bien le binaire (shim en tête, créé ci-dessus).
                constat("RESOLUTION", True,
                        f"la commande jamais lancée : exit 127 {chr(39)}opencode{chr(39)} introuvable alors que "
                        "le PATH du SERVICE le porte (shim en tête de PATH) — child_environment retire "
                        "PATH de l'enfant, l'exec ne cherche que /bin:/usr/bin (os.defpath) et rate "
                        "/usr/local/bin : le 127 qui attendait derrière le 126")
            else:
                raise SystemExit(f"[repro] non-régression rompue : commande réelle exit={code}, "
                                 f"sortie PING absente du log — le repro mesure un autre problème")
        finally:
            arrete_serveur(serveur, thread)
            os.environ.pop("PIPELINE_CGROUP_REQUIRED", None)
            os.environ.pop("PIPELINE_CGROUP_ROOT", None)
            os.environ.pop("AGENT_RUNNER_URL", None)
            os.environ.pop("AGENT_RUNNER_TOKEN", None)
            os.environ["PATH"] = chemin_original   # shim retiré : aucun effet de bord

    verdicts = {4: "AVANT correctif attendu", 0: "APRÈS correctif attendu"}
    print(f"\n{len(DEFAUTS)}/4 défauts prouvés ({verdicts.get(len(DEFAUTS), 'INATTENDU')})")
    sys.exit(1 if DEFAUTS else 0)


if __name__ == "__main__":
    main()
