"""Confinement cgroup v2 d'une commande exécutée (lot 73) — « un cgroup par exécution ».

Le groupe de processus (procgroup) ne voit pas un descendant qui refait `setsid` :
l'audit opérateur a mesuré 3 survivants sur 7 après une chaîne fork/setsid — le filet
subreaper + kill_escapees ne suit que les enfants DIRECTS, en quelques tours de scan.
Un cgroup prend le problème à l'envers : TOUT descendant — setsid, double fork, démon —
hérite du cgroup de son parent, et tuer le groupe se réduit à une écriture dans
`cgroup.kill` (noyau >= 5.14) ou à un balayage de `cgroup.procs`.

Conditions : cgroup v2 monté ET un répertoire où le pipeline peut créer un sous-groupe
(délégation systemd, montage rw de la racine cgroup dans le conteneur...). Indétectable
ou refusé : les commandes du PIPELINE (git, gitleaks...) s'exécutent EXACTEMENT comme
avant le lot 73 (killpg + subreaper + kill_escapees) — le cgroup reste un filet
SUPPLÉMENTAIRE pour elles. Les commandes de l'AGENT (opencode, npm, mvn), elles,
EXIGENT le cgroup depuis le lot 84 (bloquant sécurité n°4) : indisponible ⇒ refus
fermé avant lancement (CgroupRequiredError), sauf PIPELINE_CGROUP_REQUIRED=false
(décision explicite de l'opérateur, tracée en warning).

Variables :
- PIPELINE_CGROUP_KILL (défaut true) : tente le confinement quand il est disponible ;
- PIPELINE_CGROUP_REQUIRED (défaut true, lot 84) : le cgroup devient OBLIGATOIRE pour
  les commandes de l'agent (opencode, npm, mvn) — indisponible ⇒ la commande n'est pas
  lancée (échec fermé avant tout Popen, CgroupRequiredError). Un descendant qui
  survit à l'agent peut avancer la branche pendant la publication (bloquant sécurité
  n°2) : tourner sans filet n'est plus un silence, c'est une décision explicite
  (PIPELINE_CGROUP_REQUIRED=false) tracée en warning ;
- PIPELINE_CGROUP_ROOT (défaut /sys/fs/cgroup) : racine cgroup v2 à utiliser — pointez
  un sous-arbre délégué par systemd si l'opérateur ne veut pas déléguer la racine.

Le cycle d'une exécution : `create_run_cgroup()` crée
`<racine>/opencode-pipeline.<pid>.<nanos>` AVANT le Popen, `attach()` y déplace le pid
du chef dès le retour de Popen (entre fork et exec l'enfant est seul : tout descendant
apparaît après et hérite), et `kill_and_clean()` — appelé dans le finally de
`run_in_process_group`, succès comme échec — tue ce qui reste puis supprime le groupe.
"""
from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path

from . import env_flags

logger = logging.getLogger(__name__)

CGROUP_KILL_ENV = "PIPELINE_CGROUP_KILL"
CGROUP_REQUIRED_ENV = "PIPELINE_CGROUP_REQUIRED"
CGROUP_ROOT_ENV = "PIPELINE_CGROUP_ROOT"
DEFAULT_ROOT = Path("/sys/fs/cgroup")

# Sans cgroup.kill (noyau < 5.14) : balayage de cgroup.procs, SIGKILL à chaque pid.
_KILL_ROUNDS = 8
_KILL_WAIT_SEC = 0.1

_unavailable_logged = False


def configured_root(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get(CGROUP_ROOT_ENV) or DEFAULT_ROOT)


def enabled(environ: dict[str, str] | None = None) -> bool:
    """PIPELINE_CGROUP_KILL (défaut true = tenter quand disponible). Config() valide
    déjà la variable au démarrage (env_bool strict) : lecteur fail-closed second rempart.
    `environ` injectable pour les tests (même dialecte strict)."""
    return env_flags.env_bool(CGROUP_KILL_ENV, True, environ)


def required(environ: dict[str, str] | None = None) -> bool:
    """PIPELINE_CGROUP_REQUIRED (défaut true, lot 84) : les commandes de l'agent
    EXIGENT le confinement cgroup — indisponible ⇒ refus fermé AVANT le lancement
    (CgroupRequiredError). Config() valide la variable au démarrage (env_bool strict) ;
    lecteur fail-closed second rempart. `environ` injectable pour les tests."""
    return env_flags.env_bool(CGROUP_REQUIRED_ENV, True, environ)


def create_run_cgroup(environ: dict[str, str] | None = None) -> RunCgroup | None:
    """Croupe du run, ou None si indisponible (hors POSIX, drapeau false, racine
    absente/non v2/débit interdit). Aucune exception ne remonte : le filet cgroup est
    best-effort par construction."""
    global _unavailable_logged
    if os.name != "posix" or not enabled(environ):
        return None
    root = configured_root(environ)
    try:
        if not (root / "cgroup.controllers").is_file():
            raise OSError("racine cgroup v2 introuvable")
        path = root / f"opencode-pipeline.{os.getpid()}.{time.monotonic_ns()}"
        path.mkdir()
    except OSError as exc:
        if not _unavailable_logged:
            _unavailable_logged = True
            logger.info(
                "[cgroup] confinement indisponible (%s) : le nettoyage reste celui des "
                "groupes de processus (killpg + subreaper)", exc,
            )
        return None
    return RunCgroup(path)


def readiness(environ: dict[str, str] | None = None) -> tuple[bool, str]:
    """(prêt, détail) : le confinement est-il utilisable POUR UNE COMMANDE DE L'AGENT ?

    Lot 97 : le refus fermé du lot 84 (CgroupRequiredError) rend la cause dans le
    SERVICE agent seul ([cgroup] INFO dans ses logs) ; la sonde la rend visible où
    l'opérateur regarde — contrat /health, précontrôle de démarrage. Même geste
    qu'une exécution réelle : création d'un sous-groupe puis suppression immédiate
    (la sonde ne laisse rien derrière elle). Détail actionnable si non prêt :
    la variable à poser (CGROUP_DELEGUE, PIPELINE_CGROUP_ROOT) ou la décision
    explicite (PIPELINE_CGROUP_REQUIRED=false), pas un simple « indisponible »."""
    if os.name != "posix":
        return False, "hors POSIX : pas de cgroup (pipeline de production = Linux)"
    if not enabled(environ):
        return False, ("PIPELINE_CGROUP_KILL=false : confinement désactivé (les commandes "
                       "de l'agent sont refusées tant que PIPELINE_CGROUP_REQUIRED reste true)")
    root = configured_root(environ)
    try:
        if not (root / "cgroup.controllers").is_file():
            return False, (
                f"racine cgroup v2 introuvable sous {root} (PIPELINE_CGROUP_ROOT) : le montage "
                "du sous-arbre délégué est absent ou vide — créez-le côté hôte et pointez "
                "CGROUP_DELEGUE dessus (make cgroup-setup fait le geste, cf. "
                "docker-compose.agent.yml), ou posez PIPELINE_CGROUP_REQUIRED=false en le sachant"
            )
        path = root / f"opencode-pipeline.{os.getpid()}.{time.monotonic_ns()}"
        path.mkdir()
    except OSError as exc:
        return False, (
            f"création du sous-groupe refusée sous {root} ({type(exc).__name__}: {exc}) : "
            "le sous-arbre délégué n'appartient pas à l'UID du conteneur — chown 1000:1000 "
            "côté hôte (make cgroup-setup fait le geste, cf. docker-compose.agent.yml), ou "
            "PIPELINE_CGROUP_REQUIRED=false en le sachant"
        )
    RunCgroup(path).kill_and_clean()
    return True, f"sous-groupe créé puis supprimé sous {root} : filet opérationnel"


class RunCgroup:
    """Sous-cgroup d'UNE exécution : attach() y déplace le chef, kill_and_clean() tue
    tout ce qui reste (setsid compris) puis supprime le groupe. Toutes les opérations
    sont best-effort : un échec dégrade au comportement d'avant le lot 73, jamais plus."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def attach(self, pid: int) -> bool:
        try:
            (self.path / "cgroup.procs").write_text(f"{pid}\n", encoding="ascii")
            return True
        except OSError as exc:
            logger.debug("[cgroup] attach du pid %d dans %s impossible : %s", pid, self.path, exc)
            return False

    def kill_and_clean(self) -> int:
        """Tue tout processus restant dans le cgroup et supprime le groupe.
        Retourne le nombre de pids visés (0 : groupe déjà vide)."""
        killed = 0
        try:
            pids = self._pids()
            kill_file = self.path / "cgroup.kill"
            if kill_file.is_file():
                if pids:
                    kill_file.write_text("1\n", encoding="ascii")
                    killed = len(pids)
            else:
                sig = getattr(signal, "SIGKILL", signal.SIGTERM)
                for _ in range(_KILL_ROUNDS):
                    pids = self._pids()
                    if not pids:
                        break
                    for pid in pids:
                        try:
                            os.kill(pid, sig)
                        except OSError:
                            pass  # déjà mort entre la lecture et le kill
                        killed = max(killed, len(pids))
                    time.sleep(_KILL_WAIT_SEC)
        except OSError as exc:
            logger.debug("[cgroup] nettoyage de %s incomplet : %s", self.path, exc)
        try:
            self.path.rmdir()
        except OSError:
            pass  # un zombie peut retarder la suppression : groupe unique, sans conséquence
        return killed

    def _pids(self) -> set[int]:
        try:
            text = (self.path / "cgroup.procs").read_text(encoding="ascii")
        except OSError:
            return set()
        pids = set()
        for token in text.split():
            try:
                pids.add(int(token))
            except ValueError:
                continue
        return pids
