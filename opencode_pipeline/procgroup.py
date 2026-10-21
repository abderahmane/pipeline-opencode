"""
Lancement d'une commande dans son PROPRE groupe de processus, pour qu'un timeout tue
tout l'arbre de processus et pas seulement le processus lancé.

Pourquoi : `subprocess.run(..., timeout=...)` n'envoie SIGKILL qu'au processus direct. Or :
- `opencode run` lance lui-même des sous-processus (serveur local, LSP, et les commandes de
  l'agent : npm, mvn, git...) ;
- `npm test` lance karma, qui lance ChromeHeadless ;
- `mvn test` forke une JVM surefire.
Au timeout, ces descendants survivaient, orphelins. Ils continuaient à modifier le dépôt
pendant que le pipeline passait à la suite (commit, tâche suivante), consommaient CPU et
mémoire, et gardaient parfois le pipe de sortie ouvert.

Fonctionnement :
- La commande est lancée avec start_new_session=True. Elle a donc sa propre session et son
  propre groupe, dont l'identifiant est son pid.
- Au timeout :
  1. SIGTERM est envoyé au groupe, pour un arrêt propre.
  2. Le pipeline attend au plus kill_grace_sec.
  3. SIGKILL est envoyé au groupe, pour les descendants qui ignorent SIGTERM ou qui ont
     survécu au chef.
- Sur toute autre interruption : SIGKILL au groupe, puis l'exception est propagée.
  Exemples : un Ctrl-C, ou le SIGTERM de `docker stop`, que main.py convertit en SystemExit.
  C'est indispensable, car un groupe séparé ne reçoit plus le Ctrl-C du terminal.

Limites :
- Un descendant qui crée sa propre session (setsid, démon) sort du groupe. Sous Linux, le
  pipeline est « subreaper » : ce descendant lui est rattaché, puis tué avec sa session à la
  fin de la commande (kill_escapees ; PIPELINE_KILL_ESCAPED=false pour désactiver). Le
  balayage est itéré JUSQU'À STABILISATION (lot 84, bloquant sécurité n°4 : l'ancien
  plafond de 4 tours laissait des survivants dès la 5e génération d'une chaîne
  fork/setsid — 8 générations en laissaient 4) avec un plafond large : le scan s'arrête
  dès qu'aucun échappé n'est trouvé, le plafond borne seulement le temps de nettoyage.
- Lot 73 : quand un sous-arbre cgroup v2 délégué est disponible, la commande est EN PLUS
  placée dans son propre cgroup (cgroups.create_run_cgroup) : tout descendant — setsid
  compris, à toute profondeur — reste dedans et le finally tue ce qui reste. Indisponible :
  le comportement ci-dessus, inchangé. PIPELINE_CGROUP_KILL=false pour désactiver.
- Lot 84 (bloquant sécurité n°4) : pour les commandes de L'AGENT (opencode, npm, mvn —
  celles qui exécutent du code non fiable et peuvent repartir des descendants), le cgroup
  n'est plus facultatif : require_cgroup=True refuse de lancer la commande quand le filet
  cgroup est indisponible ou désactivé (CgroupRequiredError, échec fermé avant tout
  Popen), sauf PIPELINE_CGROUP_REQUIRED=false — décision explicite de l'opérateur,
  tracée en warning. Un survivant peut avancer la branche pendant la publication
  (bloquant n°2) : la chaîne survie→publication est fermée aux deux bouts.
- Hors POSIX (Windows), on revient au comportement de subprocess.run (pas d'exigence
  cgroup : la plate-forme n'a pas de cgroup, le pipeline de production est Linux).
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

from . import cgroups, env_flags

logger = logging.getLogger(__name__)

# Délai entre SIGTERM et SIGKILL : de quoi laisser opencode/npm/mvn s'arrêter proprement.
KILL_GRACE_SEC: float = 5.0

_USE_GROUPS = os.name == "posix"
_SIGKILL: int = getattr(signal, "SIGKILL", signal.SIGTERM)

# Descendants sortis du groupe (setsid, démon) : le pipeline devient leur « subreaper »
# (Linux), ils lui sont rattachés et sont tués à la fin de chaque commande.
# PIPELINE_KILL_ESCAPED=false désactive ce nettoyage (il suppose des commandes lancées une à une).
_PR_SET_CHILD_SUBREAPER = 36
# Lot 84 (bloquant sécurité n°4) : l'ancien plafond de 4 tours laissait des survivants
# dès la 5e génération d'une chaîne fork/setsid (8 générations reproduites → 4 survivants).
# kill_escapees boucle jusqu'à stabilisation : chaque tour attrape la génération suivante
# (rattachée au subreaper quand son parent meurt). Le plafond borne seulement le TEMPS de
# nettoyage d'une chaîne absurde : le scan s'arrête DÈS qu'aucun échappé n'est trouvé,
# comportement inchangé (1 tour) quand rien ne s'échappe.
_ESCAPE_ROUNDS = 32
_ESCAPE_WAIT_SEC = 0.2
_subreaper: bool | None = None   # None : pas encore tenté


class CgroupRequiredError(OSError):
    """Lot 84 (bloquant sécurité n°4) : la commande de l'agent exige le confinement
    cgroup (require_cgroup=True) et il est indisponible ou désactivé — la commande
    n'est PAS lancée (échec fermé avant tout Popen). Hérite d'OSError : les sites
    d'appel traitent déjà les échecs de lancement (FileNotFoundError...) sans
    crasher le pipeline ; le message porte les deux issues (déléguer un sous-arbre
    cgroup v2, ou poser PIPELINE_CGROUP_REQUIRED=false en le sachant). Lot 112 :
    quand l'attach échoue APRÈS Popen (commande tuée avant exécution), le message
    porte en plus la cause noyau (errno/strerror, p. ex. « Permission denied » —
    EACCES sur l'ancêtre commun source/destination, hors du sous-arbre délégué)
    et la remédiation (le processus du pipeline doit résider DANS le sous-arbre :
    cgroup_parent des compose + make cgroup-setup). Lot 113 : le message nomme
    AUSSI la vérification de résidence (cat /proc/self/cgroup doit montrer
    .../opencode-agent.slice/...) et le remède d'infrastructure quand
    cgroup_parent n'est pas appliqué au conteneur (docker info pour le pilote,
    cgroup-parent dans /etc/docker/daemon.json)."""


def run_in_process_group(
    cmd: Sequence[str],
    *,
    timeout: float | None = None,
    input: Any = None,
    capture_output: bool = False,
    kill_grace_sec: float = KILL_GRACE_SEC,
    require_cgroup: bool = False,
    **popen_kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Équivalent de subprocess.run(cmd, ...), sauf qu'au timeout c'est tout le groupe de
    processus qui est arrêté.

    Comme subprocess.run :
    - mêmes arguments (cwd, env, text, stdin, stdout, stderr...) ;
    - même valeur de retour ;
    - mêmes exceptions : TimeoutExpired avec la sortie partielle, FileNotFoundError, OSError.

    require_cgroup (lot 84) : True pour les commandes de l'agent — le confinement cgroup
    devient une précondition : indisponible ou désactivé ⇒ CgroupRequiredError AVANT tout
    Popen (sauf PIPELINE_CGROUP_REQUIRED=false, opt-out explicite tracé en warning).
    L'attachement impossible APRÈS Popen tue l'enfant immédiatement et lève aussi : un
    enfant lancé sans filet n'est jamais laissé courir.

    Si text=True, la sortie partielle de TimeoutExpired est décodée (errors="replace") :
    un processus tué en pleine séquence multi-octets ne perd rien, ne lève jamais
    UnicodeDecodeError, et la sortie reste du str — y compris quand un descendant sorti
    du groupe garde les pipes ouverts (voir _drain)."""
    if capture_output:
        if "stdout" in popen_kwargs or "stderr" in popen_kwargs:
            raise ValueError("stdout et stderr ne peuvent pas être utilisés avec capture_output")
        popen_kwargs["stdout"] = popen_kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        if "stdin" in popen_kwargs:
            raise ValueError("stdin et input ne peuvent pas être utilisés ensemble")
        popen_kwargs["stdin"] = subprocess.PIPE
    if _USE_GROUPS:
        popen_kwargs.setdefault("start_new_session", True)

    # FileNotFoundError / OSError au lancement : propagées telles quelles, comme subprocess.run.
    known_children = (
        _children(os.getpid()) if _kill_escaped_enabled() and enable_subreaper() else None
    )
    # Lot 73 : cgroup de l'exécution, créé AVANT le Popen ; attach best-effort juste
    # après (entre fork et exec l'enfant est seul — tout descendant hérite). None :
    # filet indisponible, comportement killpg + subreaper inchangé.
    # Lot 84 : pour les commandes de l'agent (require_cgroup=True), ce filet devient une
    # précondition — indisponible ou désactivé ⇒ refus fermé AVANT le lancement.
    cgroup: cgroups.RunCgroup | None = None
    if _USE_GROUPS:
        if require_cgroup and not cgroups.enabled():
            raise CgroupRequiredError(
                "PIPELINE_CGROUP_KILL=false : la commande de l'agent exige le confinement cgroup "
                "(bloquant sécurité n°4) — déléguez un sous-arbre cgroup v2 et rétablissez "
                "PIPELINE_CGROUP_KILL=true, ou posez PIPELINE_CGROUP_REQUIRED=false en assumant "
                "un filet limité à killpg+subreaper"
            )
        if require_cgroup and not cgroups.required():
            logger.warning(
                "[proc] PIPELINE_CGROUP_REQUIRED=false : la commande de l'agent est lancée sans "
                "exigence de cgroup (décision explicite de l'opérateur)"
            )
        # Lot 73 : tenté dans tous les cas (le filet, même sans exigence, est toujours bon
        # à prendre) ; lot 84 : pour l'agent (require_cgroup=True), l'échec REFUSE le run.
        cgroup = cgroups.create_run_cgroup()
        if require_cgroup and cgroup is None and cgroups.required():
            raise CgroupRequiredError(
                "cgroup v2 délégué indisponible : la commande de l'agent n'est PAS lancée sans "
                "filet (bloquant sécurité n°4, un survivant peut avancer la branche pendant la "
                "publication) — déléguez un sous-arbre cgroup v2 au conteneur (PIPELINE_CGROUP_ROOT, "
                "cf. docker-compose.agent.yml) ou posez PIPELINE_CGROUP_REQUIRED=false en le sachant"
            )
    try:
        proc: subprocess.Popen[Any] = subprocess.Popen(cmd, **popen_kwargs)
        if cgroup is not None and not cgroup.attach(proc.pid):
            if require_cgroup and cgroups.required():
                # L'enfant est lancé mais le filet n'a pas pu être posé : on le tue
                # IMMÉDIATEMENT (avant exec effectif dans la plupart des cas) — un
                # agent sans filet ne court jamais, même pas une fraction de seconde.
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError):
                    proc.wait(timeout=1)
                with contextlib.suppress(OSError):
                    cgroup.kill_and_clean()
                # Lot 112 : le message porte la CAUSE noyau (errno/strerror,
                # p. ex. « Permission denied » — constat runner : l'ancêtre commun
                # source/destination était la racine cgroup, hors du sous-arbre
                # délégué chowné) ET la remédiation structurelle : le processus du
                # pipeline doit RÉSIDER dans le sous-arbre délégué.
                # Lot 113 : la remédiation nomme la VÉRIFICATION de résidence
                # (cat /proc/self/cgroup → .../opencode-agent.slice/...) et le
                # remède d'infrastructure (cgroup-parent dans daemon.json) — le
                # constat du deuxième run réel (EACCES malgré le sous-arbre
                # chowné et le montage bon) désignait un cgroup_parent non
                # appliqué au conteneur, plus jamais un débat d'hypothèse.
                cause = cgroup.attach_error or "cause noyau inconnue"
                raise CgroupRequiredError(
                    f"attach cgroup impossible ({cause}) : la commande de l'agent a été tuée avant exécution "
                    "(aucun processus ne court sans filet — bloquant sécurité n°4) — le processus du pipeline "
                    "doit RÉSIDER dans le sous-arbre cgroup délégué (cgroup_parent: opencode-agent.slice des "
                    "docker-compose + montage CGROUP_DELEGUE du MÊME sous-arbre, make cgroup-setup fait le "
                    "geste) ; vérifiez la résidence : cat /proc/self/cgroup doit montrer "
                    ".../opencode-agent.slice/... (sinon cgroup_parent n'est pas appliqué au conteneur : "
                    "docker info pour le pilote, cgroup-parent dans /etc/docker/daemon.json — lot 113) "
                    "ou posez PIPELINE_CGROUP_REQUIRED=false en le sachant"
                )
            cgroup = None
    except BaseException:
        # FileNotFoundError (commande absente), OSError, CgroupRequiredError... : ne pas
        # laisser le cgroup (même vide) derrière le run.
        if cgroup is not None:
            cgroup.kill_and_clean()
        raise
    text_mode = bool(getattr(proc, "text_mode", False))
    try:
        try:
            stdout, stderr = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            logger.warning(
                "[proc] `%s` : délai de %ss dépassé — arrêt du groupe de processus %d "
                "(SIGTERM, puis SIGKILL après %ss)",
                _name(cmd), timeout, proc.pid, kill_grace_sec,
            )
            _terminate_group(proc, kill_grace_sec)
            stdout, stderr = _drain(proc, kill_grace_sec, text_mode)
            raise subprocess.TimeoutExpired(
                proc.args, timeout if timeout is not None else 0.0, output=stdout, stderr=stderr,
            ) from None
        except UnicodeDecodeError:
            # Sortie indécodable (octets invalides, séquence multi-octets coupée par un
            # kill) : subprocess.run lèverait ici une exception HORS CONTRAT (ni
            # TimeoutExpired ni OSError) et les données déjà lues seraient perdues. On
            # restitue le texte lisible (errors="replace") — jamais de crash d'encodage.
            stdout, stderr = _as_mode(proc, text_mode, *_recovered_output(proc))
        except BaseException:
            # Ctrl-C, SystemExit (SIGTERM du pipeline)... : ne laisser aucun orphelin derrière soi.
            _signal_group(proc, _SIGKILL)
            raise
    finally:
        _close_pipes(proc)
        _reap(proc, kill_grace_sec)
        if known_children is not None:
            killed = kill_escapees(known_children | {proc.pid})
            if killed:
                # Identités plafonnées à 5 : le quoi de chaque tué, sans noyer les logs.
                identities = ", ".join(
                    f"pid={p.pid} ({p.cmdline})" if p.cmdline else f"pid={p.pid}" for p in killed[:5]
                )
                logger.warning(
                    "[proc] `%s` : %d processus sorti(s) du groupe (setsid/démon) tué(s) : %s",
                    _name(cmd), len(killed), identities,
                )
        if cgroup is not None:
            # Lot 73 : le cgroup attrape ce que kill_escapees ne voit pas — descendants
            # setsid à toute profondeur. Après ça, plus RIEN de cette exécution survit.
            swept = cgroup.kill_and_clean()
            if swept:
                logger.warning(
                    "[proc] `%s` : %d processus restant(s) dans le cgroup de l'exécution tué(s)",
                    _name(cmd), swept,
                )
    return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)


def _kill_escaped_enabled() -> bool:
    # Lot 50 : lecture stricte (env_flags) — Config() a déjà validé la variable ;
    # une valeur malformée lève ici aussi (fail-closed) au lieu de retomber sur
    # le hasard du dialecte local (le défaut reste true = protection active).
    return env_flags.env_bool("PIPELINE_KILL_ESCAPED", True)


def enable_subreaper() -> bool:
    """prctl(PR_SET_CHILD_SUBREAPER) : un descendant qui quitte le groupe (setsid, double
    fork) est rattaché au pipeline au lieu de PID 1 (tini), donc retrouvable. Linux seulement."""
    global _subreaper
    if _subreaper is None:
        _subreaper = False
        if sys.platform.startswith("linux") and _USE_GROUPS:
            try:
                import ctypes

                libc = ctypes.CDLL(None, use_errno=True)
                _subreaper = libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
            except (OSError, AttributeError, ImportError):
                _subreaper = False
        if not _subreaper:
            logger.debug("[proc] subreaper indisponible : les processus sortis du groupe ne seront pas tués")
    return _subreaper is True


class ProcInfo(NamedTuple):
    pid: int
    ppid: int
    pgrp: int
    session: int
    state: str


class KilledProc(NamedTuple):
    """Processus sorti du groupe effectivement tué : pid + ligne de commande, pour
    rendre le journal d'exécution diagnosable (run réel #19 : « 1 processus tué »
    pendant un `git fetch`, sans aucune indication de QUI a été tué)."""
    pid: int
    cmdline: str


def _pid_cmdline(pid: int, limit: int = 80) -> str:
    """Ligne de commande d'un pid (NUL → espaces, tronquée) — à capturer AVANT le kill :
    /proc/<pid>/cmdline disparaît dès que le processus est récupéré. Lecture best-effort
    (chaîne vide si le pid est déjà parti). Pas de redaction : le pipeline ne transmet
    jamais de secret par argv (les valeurs sensibles voyagent par l'environnement)."""
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return ""
    text = raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    return text[:limit]


def parse_stat(text: str) -> ProcInfo | None:
    """Ligne /proc/<pid>/stat → ProcInfo. Le nom (entre parenthèses) peut contenir ')'."""
    try:
        head, _, rest = text.rpartition(")")
        fields = rest.split()
        return ProcInfo(int(head.split("(", 1)[0]), int(fields[1]), int(fields[2]), int(fields[3]), fields[0])
    except (ValueError, IndexError):
        return None


def list_processes(proc_root: Path = Path("/proc")) -> list[ProcInfo]:
    found: list[ProcInfo] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return found
    for entry in entries:
        if entry.name.isdigit():
            try:
                info = parse_stat((entry / "stat").read_text())
            except OSError:
                continue
            if info is not None:
                found.append(info)
    return found


def find_escapees(procs: Sequence[ProcInfo], me: int, known: set[int] | frozenset[int]) -> list[ProcInfo]:
    """Enfants directs du pipeline qui n'existaient pas avant la commande : des descendants
    sortis du groupe, rattachés par le subreaper."""
    return [p for p in procs if p.ppid == me and p.pid not in known]


def _children(me: int) -> set[int]:
    return {p.pid for p in list_processes() if p.ppid == me}


def _reap_pid(pid: int) -> None:
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, getattr(os, "WNOHANG", 1))


def kill_escapees(known: set[int] | frozenset[int]) -> list[KilledProc]:
    """Tue (SIGKILL) les descendants sortis du groupe et leur session, puis les récupère.
    Retourne la liste des processus tués (pid + cmdline capturée avant le kill) — vide si
    rien n'a été tué."""
    me = os.getpid()
    try:
        my_session = os.getsid(0)
    except (AttributeError, OSError):
        my_session = -1
    killed: list[KilledProc] = []
    for _ in range(_ESCAPE_ROUNDS):
        procs = list_processes()
        escapees = find_escapees(procs, me, known)
        if not escapees:
            break
        for p in escapees:
            if p.state == "Z":
                _reap_pid(p.pid)
        live = [p for p in escapees if p.state != "Z"]
        if not live:
            continue
        sessions = {p.session for p in live} - {my_session}
        targets = {p.pid for p in live} | {p.pid for p in procs if p.session in sessions and p.state != "Z"}
        for pid in sorted(targets - {me, 1} - set(known)):
            with contextlib.suppress(OSError):
                cmdline = _pid_cmdline(pid)  # avant le kill : /proc disparaît à la récupération
                os.kill(pid, _SIGKILL)
                killed.append(KilledProc(pid, cmdline))
        time.sleep(_ESCAPE_WAIT_SEC)
        for p in live:
            _reap_pid(p.pid)
    return killed


def _name(cmd: Sequence[str]) -> str:
    # Seulement l'exécutable : les arguments peuvent contenir un prompt entier.
    return os.path.basename(str(cmd[0])) if cmd else "?"


def _signal_group(proc: subprocess.Popen[Any], sig: int) -> None:
    if not _USE_GROUPS:
        with contextlib.suppress(OSError):
            if sig == _SIGKILL:
                proc.kill()
            else:
                proc.terminate()
        return
    try:
        # pgid == pid du chef (start_new_session). L'identifiant reste réservé tant que le
        # groupe a un membre : il ne peut pas désigner un processus étranger.
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass  # groupe déjà vide : plus rien à tuer
    except PermissionError as exc:
        # macOS renvoie EPERM quand il ne reste que des zombies dans le groupe.
        logger.debug("[proc] killpg(%d, %s) refusé (%s) — signal au seul processus direct", proc.pid, sig, exc)
        with contextlib.suppress(OSError):
            proc.send_signal(sig)


def _terminate_group(proc: subprocess.Popen[Any], grace: float) -> None:
    _signal_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        logger.warning("[proc] pid %d toujours vivant %ss après SIGTERM", proc.pid, grace)
    # SIGKILL est envoyé dans tous les cas : le chef a pu mourir en laissant derrière lui des
    # descendants qui ignorent SIGTERM (navigateur, serveur...).
    _signal_group(proc, _SIGKILL)


def _drain(proc: subprocess.Popen[Any], grace: float, text_mode: bool) -> tuple[Any, Any]:
    """Récupère la sortie restante après le kill. Relancer communicate() après un
    TimeoutExpired ne perd rien de ce qui a déjà été lu : les tampons internes de
    Popen persistent entre deux appels.

    Trois pièges traités ici (avant ce lot, chacun perdait la sortie partielle) :
    - UnicodeDecodeError hérite de ValueError : le except ValueError ci-dessous
      l'avalait et renvoyait (None, None) — TOUTE la sortie lue disparaissait dès
      qu'un processus tué laissait une séquence multi-octets coupée ou des octets
      invalides dans un tube. Elle est maintenant décodée avec errors="replace" ;
    - communicate() peut lever TimeoutExpired SANS sortie quand EOF arrive à la
      toute fin de la fenêtre (l'exception vient de wait(), après la lecture
      complète) : un dernier communicate() restitue alors tout ce qui a été lu,
      sans risque de blocage puisque les tubes sont fermés ;
    - la sortie partielle d'un TimeoutExpired est en bytes même en mode texte :
      elle est décodée pour respecter le contrat (str en mode texte)."""
    try:
        stdout, stderr = proc.communicate(timeout=grace)
    except subprocess.TimeoutExpired as exc:
        stdout, stderr = exc.output, exc.stderr
        if stdout is None and stderr is None and _pipes_closed(proc):
            # EOF atteint à la toute fin de la fenêtre : l'exception vient de wait(),
            # APRÈS la lecture complète — les données sont dans les tampons internes,
            # un dernier communicate() les restitue sans risque de blocage.
            try:
                return proc.communicate(timeout=grace)
            except (subprocess.TimeoutExpired, UnicodeDecodeError):
                stdout, stderr = _recovered_output(proc)
        elif stdout is None and stderr is None:
            logger.warning(
                "[proc] un descendant sorti du groupe garde la sortie du pid %d ouverte : sortie tronquée",
                proc.pid,
            )
    except UnicodeDecodeError:
        stdout, stderr = _recovered_output(proc)
    except ValueError:  # tubes déjà fermés : tenter de restituer ce qui a été lu
        stdout, stderr = _recovered_output(proc)
    return _as_mode(proc, text_mode, stdout, stderr)


def _pipes_closed(proc: subprocess.Popen[Any]) -> bool:
    """Tous les tubes de capture fermés (EOF atteint) : un communicate() supplémentaire
    ne peut plus bloquer sur une lecture."""
    return all(stream is None or stream.closed for stream in (proc.stdout, proc.stderr))


def _recovered_output(proc: subprocess.Popen[Any]) -> tuple[bytes | None, bytes | None]:
    """Restitue tout ce que communicate() a lu (tentatives confondues) depuis les
    tampons internes de Popen (_fileobj2output, CPython >= 3.6 ; les listes restent
    en bytes bruts même en mode texte, le décodage ne se fait qu'à la fin). Attribut
    privé : accès défendu (getattr) — si CPython le renomme, on redevient aussi
    aveugle qu'avant le lot, jamais pire."""
    buffers = getattr(proc, "_fileobj2output", None)
    if not isinstance(buffers, dict):
        return None, None

    def joined(stream: Any) -> bytes | None:
        chunks = buffers.get(stream)
        return b"".join(chunks) if chunks else None

    return joined(proc.stdout), joined(proc.stderr)


def _as_mode(proc: subprocess.Popen[Any], text_mode: bool, stdout: Any, stderr: Any) -> tuple[Any, Any]:
    """Mode texte : décode la sortie partielle encore en bytes avec errors="replace"
    (un processus tué en pleine écriture ne doit ni crasher la collecte, ni faire
    perdre ce qui précède). Mode binaire : rendu tel quel."""
    if not text_mode:
        return stdout, stderr
    return _decode_partial(proc.stdout, stdout), _decode_partial(proc.stderr, stderr)


def _decode_partial(stream: Any, data: Any) -> Any:
    """Décode une sortie partielle avec le jeu de caractères du tube et errors=
    "replace" (comme la capture du service agent), traduction \r\n -> \n incluse."""
    if not isinstance(data, (bytes, bytearray)):
        return data
    encoding = getattr(stream, "encoding", None) or "utf-8"
    text = bytes(data).decode(encoding, errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _close_pipes(proc: subprocess.Popen[Any]) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()


def _reap(proc: subprocess.Popen[Any], grace: float) -> None:
    if proc.returncode is None:
        try:
            proc.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            logger.warning("[proc] pid %d non récupéré après %ss", proc.pid, grace)
