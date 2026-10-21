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

Lot 112 (constat runner GitHub, premier cycle réel : « CgroupRequiredError: attach
cgroup impossible », exit 126 à 0,0 s) : créer le sous-groupe réussissait, l'ATTACH
était refusé (EACCES). Cause : le conteneur du pipeline vit dans le scope cgroup du
démon Docker (ex. /system.slice/docker-<id>.scope), HORS du sous-arbre délégué monté
comme /sys/fs/cgroup ; cgroup v2 exige l'écriture sur cgroup.procs de l'ANCÊTRE COMMUN
source/destination — ici la racine cgroup, propriété de root — et le chown du sous-arbre
ne suffit pas. Deux conséquences, toutes deux dans ce lot : `attach()` journalise
l'échec en WARNING (chemin, pid, errno/strerror) et mémorise la cause pour le message
de `CgroupRequiredError` ; `readiness()` fait un VRAI attach d'un enfant jetable (plus
un simple mkdir) — l'échec apparaît au précontrôle et à /health, AVANT de toucher au
statut d'une issue. La remédiation structurelle : faire vivre le conteneur DANS le
sous-arbre délégué (`cgroup_parent: opencode-agent.slice` des deux compose + montage
CGROUP_DELEGUE du même sous-arbre, cf. make cgroup-setup) — l'ancêtre commun devient
le sous-arbre chowné 1000.

Lot 113 (constat du deuxième run réel : la preuve lot 112 a fermé le run — mkdir OK,
EACCES à l'écriture du pid — ALORS que le montage pointait le bon sous-arbre chowné) :
doc noyau, l'EACCES désigne l'écriture refusée sur cgroup.procs de la DESTINATION ou de
l'ANCIÊTRE COMMUN ; la destination était à nous, donc l'ancêtre commun vu par le noyau
était ENCORE la racine root — le scope du conteneur n'était PAS dans le sous-arbre
malgré cgroup_parent (un défaut de PORTÉE de cgroup namespace donnerait ENOENT :
cgroupns=host était donc bien appliqué). Le diagnostic devient vérifiable : cgroup_soi()
lit /proc/self/cgroup (0::/…), les messages d'échec l'affichent avec la résidence
attendue (.../opencode-agent.slice/...) et nomment le remède d'infrastructure
(cgroup-parent dans /etc/docker/daemon.json — le démon place LUI-MÊME tous les
conteneurs dans le sous-arbre, indépendamment du support de cgroup_parent par compose).

Lot 115 (constat du troisième run réel — pipeline #14 : la preuve ferme toujours le
run, refus fail-closed, message d'annotation STATIQUE identique pour les exits 3 et 1 —
indiscernable depuis les seules annotations) : deux maillons restaient non garantis —
le chown posé en préparation peut être perdu avant la sonde (~15 min de build :
systemd matérialise la slice au PREMIER scope créé dedans et peut recycler une slice
redevenue vide), et la propriété du montage n'était qu'AFFICHÉE par la sonde du
workflow, jamais REFUSÉE. Ici : `possession()` rend la possession (uid/gid/mode)
d'un chemin cgroup lisible dans les diagnostics, `possession_montage()` REFUSE un
montage qui n'appartient pas à l'UID du conteneur (avec le remède), et les détails
d'échec de readiness()/attach() portent la possession constatée — un « attach refusé »
avec mkdir OK désigne sans ambiguïté un ancêtre commun non possédé.
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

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


def cgroup_soi(texte: str | None = None) -> str:
    """Lot 113 : le cgroup du processus courant, lu dans /proc/self/cgroup (ligne
    « 0::/… », la vue cgroup v2 unifiée) — LA preuve de résidence. Dans le sous-arbre
    délégué (.../opencode-agent.slice/...), l'ancêtre commun d'un attach est chowné
    1000 et la migration est permise ; hors du sous-arbre, cet ancêtre est la racine
    (root) et le noyau refuse (EACCES). Affiché dans le WARNING d'attach() et dans le
    détail d'échec de readiness() : l'opérateur VÉRIFIE le placement au lieu de
    débattre d'une hypothèse. `texte` injectable pour les tests (contenu de
    /proc/self/cgroup) ; illisible/introuvable : « (illisible) » jamais muet."""
    if texte is None:
        try:
            texte = Path("/proc/self/cgroup").read_text(encoding="ascii", errors="replace")
        except OSError:
            return "(illisible)"
    for ligne in texte.splitlines():
        if ligne.startswith("0::"):
            return ligne[3:].strip() or "/"
    return "(illisible)"


def possession(chemin: Path | str) -> str:
    """Lot 115 : la possession (uid/gid/mode) d'un chemin cgroup, pour les
    diagnostics — « attach refusé » avec mkdir OK = ancêtre commun non possédé :
    le message AFFICHE la possession constatée au lieu de laisser l'opérateur
    deviner. Illisible : nommé (« stat impossible »), jamais muet."""
    try:
        st = os.stat(chemin)
    except OSError as exc:
        return f"{chemin} (stat impossible : {type(exc).__name__}: {exc})"
    return f"{chemin} uid={st.st_uid} gid={st.st_gid} mode={st.st_mode & 0o7777:04o}"


def possession_montage(
    racine: Path | str,
    attendu: int = 1000,
    stat_fn: Callable[[Path | str], Any] | None = None,
) -> tuple[bool, str]:
    """Lot 115 : le sous-arbre monté dans le conteneur appartient-il à l'UID du
    conteneur ? (prêt, message) — le lot 113 AFFICHAIT la propriété du montage
    sans la faire respecter : un montage root-owned laisse mkdir réussir dans
    certains cas mais refuse la migration (ancêtre commun non possédé, EACCES
    garanti) — ici la possession est REFUSÉE avec le remède AVANT la sonde.
    `stat_fn` injectable pour les tests (aucune dépendance à un cgroup réel) ;
    racine illisible : nommé (« montage absent ou vide »), jamais muet."""
    lire: Callable[[Path | str], Any] | None = stat_fn
    try:
        if lire is not None:
            st = lire(racine)
            stp = lire(Path(racine) / "cgroup.procs")
        else:
            st = os.stat(racine)
            stp = os.stat(Path(racine) / "cgroup.procs")
    except OSError as exc:
        return False, (
            f"propriété du montage : {racine} illisible ({type(exc).__name__}: {exc}) — le montage "
            "du sous-arbre délégué est absent ou vide : vérifiez CGROUP_DELEGUE et le montage "
            "/sys/fs/cgroup des compose (make cgroup-setup fait le geste côté hôte)"
        )
    ligne = (
        f"propriété du montage : {racine} uid={st.st_uid}, cgroup.procs uid={stp.st_uid} "
        f"(attendu : {attendu})"
    )
    if st.st_uid != attendu or stp.st_uid != attendu:
        return False, (
            ligne
            + " — REFUSÉE : le sous-arbre monté n'appartient pas à l'UID du conteneur — le chown "
            "posé en préparation a été PERDU (matérialisation systemd de la slice, recyclage "
            "d'une slice redevenue vide) : re-poser le chown côté hôte (make cgroup-setup fait "
            "le geste) et relancer ; sans possession de l'ancêtre commun, l'attach est refusé "
            "(EACCES garanti)"
        )
    return True, ligne


def readiness(environ: dict[str, str] | None = None) -> tuple[bool, str]:
    """(prêt, détail) : le confinement est-il utilisable POUR UNE COMMANDE DE L'AGENT ?

    Lot 97 : le refus fermé du lot 84 (CgroupRequiredError) rend la cause dans le
    SERVICE agent seul ([cgroup] INFO dans ses logs) ; la sonde la rend visible où
    l'opérateur regarde — contrat /health, précontrôle de démarrage. Détail
    actionnable si non prêt : la variable à poser (CGROUP_DELEGUE,
    PIPELINE_CGROUP_ROOT) ou la décision explicite (PIPELINE_CGROUP_REQUIRED=false),
    pas un simple « indisponible ».

    Lot 112 : la sonde fait le geste EXACT d'une exécution — plus un simple
    mkdir/rmdir qui donnait un faux « filet opérationnel » (le constat runner :
    mkdir OK, attach EACCES, première commande de l'agent morte à 0,0 s). Elle
    lance un enfant jetable dans sa propre session, l'attache POUR DE VRAI au
    sous-groupe (écriture cgroup.procs, même code que RunCgroup.attach), le tue,
    le récupère puis supprime le sous-groupe — sans rien laisser derrière elle,
    y compris en cas d'échec partiel (kill + wait de l'enfant, nettoyage du
    sous-groupe dans un finally)."""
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
            "PIPELINE_CGROUP_REQUIRED=false en le sachant — possession constatée : "
            f"{possession(root)}, {possession(root / 'cgroup.procs')}"
        )
    return _probe_attach(root, path)


def _probe_attach(root: Path, path: Path) -> tuple[bool, str]:
    """Lot 112 : le VRAI test de l'attach — le mkdir seul ne prouvait rien.

    Un enfant jetable (`python -c sleep`, sa propre session comme les commandes
    de l'agent) est lancé puis attaché au sous-groupe par le MÊME code qu'une
    exécution réelle (RunCgroup.attach : écriture de cgroup.procs). Sur le
    constat runner, c'est ICI que l'EACCES apparaît : l'ancêtre commun entre le
    cgroup du conteneur (hors du sous-arbre délégué) et le sous-groupe est la
    racine cgroup, propriété de root — le noyau refuse la migration même quand
    le sous-arbre est chowné. Le finally garantit l'absence de résidu dans tous
    les cas : enfant tué et récupéré, sous-groupe supprimé (sur une racine
    factice de test, le fichier cgroup.procs écrit par la sonde est retiré —
    sur un cgroup réel le rmdir du noyau l'efface avec le groupe)."""
    child: subprocess.Popen[Any] | None = None
    try:
        try:
            child = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return False, (
                f"sonde d'attach impossible (enfant jetable non lancé : {type(exc).__name__}: {exc}) : "
                "l'interpréteur du pipeline doit pouvoir forker pour que le précontrôle vérifie le filet"
            )
        sonde = RunCgroup(path)
        if not sonde.attach(child.pid):
            cause = sonde.attach_error or "cause inconnue"
            # Lot 113 : le détail VERIFIE la résidence (cgroup_soi) au lieu de
            # la supposer — EACCES avec sous-groupe créé = ancêtre commun hors
            # du sous-arbre (racine root), donc cgroup_parent non appliqué au
            # conteneur : le remède d'infrastructure est nommé (cgroup-parent
            # dans daemon.json), la résidence attendue est donnée à comparer.
            return False, (
                f"attach refusé sous {root} ({cause}) : créer le sous-groupe réussit mais le noyau "
                "refuse d'y déplacer un pid — le processus du pipeline ne réside pas dans le sous-arbre "
                "délégué (l'ancêtre commun source/destination est hors du sous-arbre, propriété de root) — "
                f"cgroup du processus (d'après /proc/self/cgroup) : 0::{cgroup_soi()} — il doit montrer "
                ".../opencode-agent.slice/... : sinon cgroup_parent n'est pas appliqué au conteneur "
                "(vérifiez le pilote : docker info ; posez cgroup-parent dans /etc/docker/daemon.json, "
                "le démon place lui-même tous les conteneurs dans le sous-arbre — cf. make cgroup-setup) ; "
                f"possession constatée du montage : {possession(root)}, {possession(root / 'cgroup.procs')} "
                "(uid autre que 1000 = chown perdu : re-poser make cgroup-setup côté hôte) ; "
                "faites vivre le conteneur DANS le sous-arbre délégué (cgroup_parent: opencode-agent.slice "
                "des deux docker-compose, montage CGROUP_DELEGUE du MÊME sous-arbre, make cgroup-setup "
                "fait le geste), ou posez PIPELINE_CGROUP_REQUIRED=false en le sachant"
            )
        return True, (
            f"attach vérifié sous {root} (pid {child.pid} déplacé dans {path.name} puis tué, "
            "sous-groupe supprimé) : filet opérationnel"
        )
    finally:
        if child is not None:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                child.kill()
                child.wait(timeout=2)
        RunCgroup(path).kill_and_clean()   # tue un éventuel restant + rmdir
        with contextlib.suppress(OSError):
            # Racine factice (tests/repro) : le write de la sonde a créé un vrai
            # fichier cgroup.procs que seul un cgroup RÉEL efface au rmdir.
            (path / "cgroup.procs").unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            path.rmdir()


class RunCgroup:
    """Sous-cgroup d'UNE exécution : attach() y déplace le chef, kill_and_clean() tue
    tout ce qui reste (setsid compris) puis supprime le groupe. Toutes les opérations
    sont best-effort : un échec dégrade au comportement d'avant le lot 73, jamais plus."""

    def __init__(self, path: Path) -> None:
        self.path = path
        # Lot 112 : la cause du dernier échec d'attach (errno/strerror du noyau) —
        # None si aucun attach n'a échoué. Portée dans le message de
        # CgroupRequiredError (procgroup) et dans le détail de readiness() : le
        # constat runner (EACCES) doit être lisible où l'opérateur regarde.
        self.attach_error: str | None = None

    def attach(self, pid: int) -> bool:
        try:
            (self.path / "cgroup.procs").write_text(f"{pid}\n", encoding="ascii")
            return True
        except OSError as exc:
            self.attach_error = f"{type(exc).__name__}: {exc}"
            # Lot 112 : WARNING (et plus DEBUG) — un attach refusé tue la commande
            # de l'agent (bloquant sécurité n°4) : invisible en DEBUG, l'échec
            # restait muet dans les logs du run (constat runner, 0,0 s).
            # Lot 113 : le WARNING porte en plus la résidence VÉRIFIÉE du
            # processus (cgroup_soi) — mkdir OK + EACCES = ancêtre commun hors
            # du sous-arbre : c'est le PLACEMENT qui manque, le message le rend
            # vérifiable d'un coup d'œil (0::/... doit montrer la slice).
            logger.warning(
                "[cgroup] attach du pid %d dans %s impossible (errno=%s, strerror=%s) : la migration "
                "du processus est refusée par le noyau — l'ancêtre commun source/destination est "
                "probablement hors du sous-arbre délégué (cf. cgroup_parent des docker-compose) — "
                "cgroup du processus (d'après /proc/self/cgroup) : 0::%s ; s'il ne montre pas "
                ".../opencode-agent.slice/..., cgroup_parent n'est pas appliqué au conteneur "
                "(docker info pour le pilote ; cgroup-parent dans /etc/docker/daemon.json) ; "
                "possession constatée du montage : %s, %s (uid autre que 1000 = chown perdu : "
                "re-poser make cgroup-setup côté hôte)",
                pid, self.path, exc.errno, exc.strerror, cgroup_soi(),
                possession(self.path.parent), possession(self.path.parent / "cgroup.procs"),
            )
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
