#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 96, l'état Docker Compose qui bloque egress-up).

Constat réel (`make check-agent`, journal opérateur) : après le WARN bénin
« Found orphan containers (opencode-pipeline-agent-1) » — l'agent appartient à
l'invocation fusionnée egress+agent, même projet compose, et l'invocation
egress seule ne le définit pas — le `up` a échoué :

  ✘ Container opencode-pipeline-egress-proxy-1  Error response from daemon:
    container 4e551bf40cc2… is not connected to the network
    opencode-pipeline_pipeline-internal
  ⠋ Network opencode-pipeline_pipeline-internal Removing
  Error response from daemon: container 4e551bf40cc2… is not connected to the
  network opencode-pipeline_pipeline-internal

Cause : ENDPOINT RÉSEAU FANTÔME — après la mort brutale d'un conteneur
(kill -9, reboot dur de l'hôte, OOM du démon) ou une interruption pendant un
up/down antérieur, le démon garde la trace de connexion de l'ancien conteneur
egress-proxy sur le réseau `pipeline-internal` ; il refuse alors à la fois la
recréation du conteneur ET la suppression du réseau pendant le nettoyage de
compose. Tant que l'état n'est pas purgé à la main (rm -f des conteneurs,
disconnect -f, network rm), `make egress-up` échoue quoi qu'on fasse.

Prouve les 3 manques de l'état lot 95 (faux binaire `docker` sur PATH — aucun
démon, aucun réseau réel) :
  1. STALE-UP — sur un démon qui refuse le premier `up` avec l'erreur exacte
     de l'opérateur, `make egress-up` échoue DÉFINITIVEMENT (rc≠0, un seul
     up journalisé) : aucune récupération n'existe.
  2. RECUP — aucune séquence de récupération n'est déclenchée après l'échec
     (ni rm -f des conteneurs du projet, ni purge des réseaux) ; APRÈS, le
     journal prouve up(échec) → ps → rm -f → network ls → network rm →
     up(ok), rc=0 — et en état SAIN, aucune suppression (le réessai ne part
     que sur échec).
  3. RESIDU — quand l'endpoint fantôme SURVIT à la suppression du conteneur
     (pire cas), aucun `network disconnect -f` ne vient purger ce que
     `network inspect` liste encore.

Exécution : python3 scripts/repro_lot96_egress_stale.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif (état lot 95),
            0/3 APRÈS. L'état AVANT est matérialisé par git archive du commit
            lot 95 (f4e9e34) — les snapshots automatiques s'intercalent entre
            les commits de lot, HEAD~1 n'est PAS le commit lot 95.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

BASE_LOT95 = "f4e9e34"
RESEAU = "opencode-pipeline_pipeline-internal"
FANTOME = "4e551bf40cc2631f07d988ae29155315ca96aa5cb4f693f47e56242ba0dcbd76"
ERREUR_DAEMON = (
    "Error response from daemon: container " + FANTOME
    + " is not connected to the network " + RESEAU
)

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print("[DÉFAUT] " + id_ + " : " + preuve)
    else:
        print("[corrigé] " + id_ + " : " + preuve)


# ------------------------------------------------------------------ faux docker
STUB_LIGNES = [
    "#!/usr/bin/env python3",
    "# Faux binaire docker (repro lot 96) : journalise chaque appel et simule",
    "# un démon à endpoint fantôme selon FAUX_MODE (stale / residu / sain).",
    "import os, sys",
    "args = sys.argv[1:]",
    "journal = os.environ['FAUX_JOURNAL']",
    "etat = os.environ['FAUX_ETAT']",
    "mode = os.environ.get('FAUX_MODE', 'stale')",
    "ups = os.path.join(etat, 'ups')",
    "purge = os.path.join(etat, 'purge')",
    "deconnecte = os.path.join(etat, 'deconnecte')",
    "def sortie(rc, texte=''):",
    "    with open(journal, 'a', encoding='utf-8') as f:",
    "        f.write(str(rc) + ' ' + ' '.join(args) + chr(10))",
    "    if texte:",
    "        sys.stderr.write(texte + chr(10))",
    "    sys.exit(rc)",
    "if not args:",
    "    sortie(0)",
    "if args[0] == 'compose':",
    "    rest = args[1:]",
    "    if rest and rest[0] == '-f':",
    "        rest = rest[2:]",
    "    if rest[:1] != ['up']:",
    "        sortie(0)  # config / autres sous-commandes compose : succès",
    "    n = int(open(ups).read() or '0') if os.path.exists(ups) else 0",
    "    with open(ups, 'w') as f:",
    "        f.write(str(n + 1))",
    "    if mode in ('stale', 'residu') and n == 0:",
    "        sortie(1, '''" + ERREUR_DAEMON + "''')",
    "    sortie(0)",
    "# --- le reste n'est atteint que par la cible egress-reset (via $(MAKE)) ---",
]

STUB_RESET_LIGNES = [
    "if args[:2] == ['ps', '-aq']:",
    "    print('4e551bf40cc2')",
    "    print('aa1bb2cc3dd4')",
    "    sortie(0)",
    "if args[:2] == ['rm', '-f']:",
    "    open(purge, 'w').write('1')",
    "    sortie(0)",
    "if args[:2] == ['network', 'ls']:",
    "    print('" + RESEAU + "')",
    "    sortie(0)",
    "if args[:2] == ['network', 'inspect']:",
    "    vivant = os.path.exists(deconnecte) or (mode == 'stale' and os.path.exists(purge))",
    "    if not vivant:",
    "        print('4e551bf40cc2 ')",
    "    sortie(0)",
    "if args[:2] == ['network', 'disconnect']:",
    "    open(deconnecte, 'w').write('1')",
    "    sortie(0)",
    "if args[:2] == ['network', 'rm']:",
    "    if mode == 'residu' and not os.path.exists(deconnecte):",
    "        sortie(1, 'Error response from daemon: " + RESEAU + " has active endpoints')",
    "    sortie(0)",
    "sortie(0)",
]

NL = chr(10)
STUB_SOURCE = NL.join(STUB_LIGNES + STUB_RESET_LIGNES) + NL


def _fabrique_stub(travail: Path, mode: str) -> tuple[Path, Path, Path]:
    """Faux `docker` exécutable + fichiers d'état ; renvoie (bin, journal, etat)."""
    bin_dir = travail / ("bin-" + mode)
    bin_dir.mkdir()
    etat = bin_dir / "etat"
    etat.mkdir()
    (etat / "ups").write_text("0", encoding="utf-8")
    journal = bin_dir / "journal"
    script = bin_dir / "docker"  # nom EXACT : résolution via PATH de make
    script.write_text(STUB_SOURCE, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir, journal, etat


def _make_egress_up(racine: Path, bin_dir: Path, etat: Path, mode: str) -> subprocess.CompletedProcess[str]:
    """`make egress-up` avec le faux docker en tête de PATH."""
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["FAUX_MODE"] = mode
    env["FAUX_ETAT"] = str(etat)
    env["FAUX_JOURNAL"] = str(etat.parent / "journal")
    return subprocess.run(
        ["make", "-C", str(racine), "egress-up"],
        capture_output=True, text=True, timeout=120, env=env,
    )


def _journal(journal: Path) -> list[str]:
    return journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []


# ------------------------------------------------------------------- constats
def repro_stale_up(avant: Path, travail: Path) -> None:
    """STALE-UP : sur démon à endpoint fantôme, make egress-up sans récupération."""
    bin_dir, journal, etat = _fabrique_stub(travail, "stale-avant")
    r_avant = _make_egress_up(avant, bin_dir, etat, "stale")
    ups = int((etat / "ups").read_text())
    if r_avant.returncode == 0 or ups != 1 or not any(
        ligne_j.startswith("1 compose") for ligne_j in _journal(journal)
    ):
        constat(
            "STALE-UP",
            False,
            "l'état AVANT ne reproduit pas le constat : rc=" + str(r_avant.returncode)
            + ", ups=" + str(ups),
        )
        return
    bin_dir, journal, etat = _fabrique_stub(travail, "stale-apres")
    r_apres = _make_egress_up(RACINE, bin_dir, etat, "stale")
    ups_apres = int((etat / "ups").read_text())
    if r_apres.returncode == 0 and ups_apres == 2:
        constat(
            "STALE-UP",
            False,
            "make egress-up survit au démon défaillant : premier up échoué "
            "(erreur daemon exacte de l'opérateur), egress-reset purge l'état "
            "du projet, second up réussi — rc=0, 2 tentatives",
        )
    else:
        constat(
            "STALE-UP",
            True,
            "make egress-up échoue toujours sur l'endpoint fantôme (rc="
            + str(r_apres.returncode) + ", ups=" + str(ups_apres) + ") : le démon "
            "refuse la recréation du conteneur et compose échoue à son tour sur "
            "la suppression du réseau — aucune récupération",
        )


def _journal_prouve_recup(journal: Path) -> tuple[bool, str]:
    j = _journal(journal)
    motifs = ["rm -f 4e551bf40cc2 aa1bb2cc3dd4", "network ls --filter", "network rm"]
    manques = [m for m in motifs if not any(m in ligne_j for ligne_j in j)]
    premier_up = next((ligne_j for ligne_j in j if ligne_j.startswith("1 compose")), None)
    second_up = next(
        (ligne_j for ligne_j in j if ligne_j.startswith("0 compose") and "up -d" in ligne_j), None
    )
    if premier_up is None or second_up is None:
        return False, "séquence up(échec) → up(ok) absente du journal"
    if manques:
        return False, "purge incomplète : " + ", ".join(manques)
    return True, ""


def repro_recup(travail: Path) -> None:
    """RECUP : la séquence de récupération est journalisée après l'échec — et
    en état sain, le réessai ne part pas : aucune suppression."""
    bin_dir, journal, etat = _fabrique_stub(travail, "recup")
    r = _make_egress_up(RACINE, bin_dir, etat, "stale")
    ok, detail = _journal_prouve_recup(journal)
    if r.returncode != 0:
        ok = False
        detail = "make egress-up a échoué (rc=" + str(r.returncode) + ") : " + detail
    # Garde SAIN : en état sain, aucun rm/du tout — le réessai ne part que sur échec.
    bin_sain, journal_sain, etat_sain = _fabrique_stub(travail, "sain")
    r_sain = _make_egress_up(RACINE, bin_sain, etat_sain, "sain")
    j_sain = _journal(journal_sain)
    destructeur = [
        ligne_j for ligne_j in j_sain
        if " rm -f" in ligne_j or "network rm" in ligne_j or "disconnect" in ligne_j
    ]
    if r_sain.returncode != 0 or destructeur:
        ok = False
        detail += " ; état sain : rc=" + str(r_sain.returncode) + ", suppressions=" + str(len(destructeur))
    if ok:
        constat(
            "RECUP",
            False,
            "après le premier up échoué, le journal prouve ps → rm -f des "
            "conteneurs du projet → purge des réseaux → second up réussi "
            "(rc=0), et en état sain : un seul up, zéro suppression",
        )
    else:
        constat(
            "RECUP",
            True,
            "aucune récupération après l'échec du premier up (" + detail
            + ") : l'opérateur doit purger l'état à la main",
        )


def repro_residu(travail: Path) -> None:
    """RESIDU : un endpoint qui survit au rm -f doit être déconnecté de force."""
    bin_dir, journal, etat = _fabrique_stub(travail, "residu")
    r = _make_egress_up(RACINE, bin_dir, etat, "residu")
    j = _journal(journal)
    disconnect = [ligne_j for ligne_j in j if "disconnect -f" in ligne_j]
    rm_apres_disconnect = False
    if disconnect:
        i_disconnect = j.index(disconnect[0])
        rm_apres_disconnect = any(
            "network rm" in ligne_j
            for ligne_j in j[i_disconnect:] if ligne_j.startswith("0 ")
        )
    if r.returncode == 0 and disconnect and rm_apres_disconnect:
        constat(
            "RESIDU",
            False,
            "l'endpoint fantôme qui survit au rm -f est déconnecté de force "
            "(network disconnect -f, appelé avant network rm) : le pire cas "
            "est couvert sans intervention manuelle",
        )
    else:
        constat(
            "RESIDU",
            True,
            "aucun disconnect -f devant un endpoint qui survit au rm -f "
            "(rc=" + str(r.returncode) + ") : le réseau reste non supprimable, "
            "make egress-up échouera à nouveau",
        )


def _materieliser_avant(travail: Path) -> Path | None:
    """État lot 95 (BASE_LOT95) extrait par git archive dans le travail."""
    avant = travail / "avant-lot95"
    avant.mkdir()
    r = subprocess.run(
        ["git", "-C", str(RACINE), "archive", BASE_LOT95, "--", "."],
        capture_output=True, timeout=60,
    )
    if r.returncode != 0:
        print(
            "état AVANT non matérialisable ici (git archive sur un arbre sans .git) : "
            "constats joués sur RACINE seul (" + r.stderr.decode()[:120].strip() + ")"
        )
        return None
    subprocess.run(["tar", "-x", "-C", str(avant)], input=r.stdout, check=True, timeout=60)
    return avant


def main() -> int:
    print("Repro lot 96 sur : " + str(RACINE))
    if shutil.which("make") is None:
        print("make introuvable : reproduction impossible")
        return 2
    travail = Path(tempfile.mkdtemp(prefix="repro-lot96-"))
    try:
        avant = _materieliser_avant(travail)
        if avant is not None:
            repro_stale_up(avant, travail)
            repro_recup(travail)
            repro_residu(travail)
        else:
            repro_stale_up(RACINE, travail)  # repli : constat APRÈS seul
            repro_recup(travail)
            repro_residu(travail)
    finally:
        subprocess.run(["rm", "-rf", str(travail)], check=False)
    total = len(DEFAUTS)
    print(chr(10) + str(total) + "/3 défauts prouvés (attendu : 3/3 AVANT lot 95, 0/3 APRÈS)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())
