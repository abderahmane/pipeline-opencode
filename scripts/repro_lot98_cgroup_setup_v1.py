#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 98, hôte sans cgroup v2 non nommé) — état lot 97.

Constat réel (run opérateur sur un hôte SANS cgroup v2 délégable : conteneur
k8s en cgroup v1, /sys/fs/cgroup tmpfs en lecture seule) : l'opérateur qui suit
le chemin prévu échoue deux fois — `make check-agent` refuse (voulu, lot 84) en
renvoyant à `make cgroup-setup`, et `make cgroup-setup` répond « cgroup v2
indisponible sur l'hôte — cf. GUIDE_EXPLOITATION.md § 7 » : un renvoi à la doc,
sans le cas détecté, sans la racine fautive, sans la sortie de secours. Or sur
un tel hôte le geste hôte est une impasse STRUCTURELLE : la seule voie est
l'opt-out explicite (PIPELINE_CGROUP_REQUIRED=false dans .env.agent, filet
limité killpg+subreaper, tracé en warning) — que rien ne mettait en face du cas.

Prouve les 5 manques de l'état lot 97, en lisant l'arbre sondé (Makefile,
.env.agent.example, GUIDE_EXPLOITATION.md) et en EXÉCUTANT pour de vrai la
recette cgroup-setup :
  1. ROOT — la recette ignore PIPELINE_CGROUP_ROOT (chemin /sys/fs/cgroup en
     dur) : le message ne peut pas citer la racine fautive réelle du code
     (cgroups.configured_root).
  2. V1 — un hôte cgroup v1 (hiérarchies memory/pids/systemd) n'est pas
     détecté : le message reste générique, l'impossibilité structurelle n'est
     pas dite, l'issue (hôte v2 ou opt-out) n'est pas nommée.
  3. VIDE — la branche générique (racine absente/vide) ne nomme pas
     l'opt-out PIPELINE_CGROUP_REQUIRED=false.
  4. EXAMPLE — .env.agent.example (le fichier que l'opérateur recopie) ne
     documente pas l'opt-out.
  5. GUIDE — GUIDE_EXPLOITATION.md § 7 n'a pas d'entrée pour ce cas.

Méthode d'exécution déterministe (aucun sudo, aucun docker, aucun root) : la
recette de l'arbre sondé est extraite, convertie sh (moule lot 96 :
continuations rejoignies, échappements make dé-échappés), la racine système
éventuelle du TEXTE est substituée par une racine factice, puis le script est
lancé avec PIPELINE_CGROUP_ROOT pointé sur cette racine factice (créée dans un
répertoire temporaire : cas v1 avec memory/pids/systemd, cas vide). Le garde
de la recette sort en exit 1 AVANT tout sudo dans les deux cas : rien ne peut
être créé. La substitution garantit le déterminisme sur TOUT hôte (y compris
un hôte cgroup v2 où la recette non substituée atteindrait les commandes
sudo) : le constat porte sur la LOGIQUE de la recette, pas sur la machine.

Exécution : python3 scripts/repro_lot98_cgroup_setup_v1.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/5 défauts prouvés — attendu 5/5 AVANT correctif, 0/5 APRÈS.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")


def extraire_recette(makefile: Path, cible: str) -> str:
    """La recette d'une cible : les lignes tabulées qui suivent `<cible>:`."""
    lignes = makefile.read_text(encoding="utf-8").splitlines()
    debut = next(
        i for i, ligne in enumerate(lignes) if re.fullmatch(rf"{re.escape(cible)}:(\s.*)?", ligne)
    )
    fin = debut + 1
    while fin < len(lignes) and lignes[fin].startswith("\t"):
        fin += 1
    return "\n".join(lignes[debut + 1 : fin])


def vers_shell(recette: str, racine_factice: str) -> str:
    """Script sh équivalent, racine système du TEXTE substituée par la racine
    factice (déterminisme sur tout hôte — cf. docstring), échappements make
    dé-échappés, @ silencieux retiré."""
    script = recette.replace("\\\n", " ")
    script = script.lstrip("\t")
    if script.startswith("@"):
        script = script[1:]
    script = script.replace("/sys/fs/cgroup", racine_factice)
    return script.replace("$$", "$")


def exec_recette(script: str, racine: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PIPELINE_CGROUP_ROOT"}
    env["PIPELINE_CGROUP_ROOT"] = racine
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, timeout=30, env=env, cwd=cwd)


def main() -> int:
    makefile = RACINE / "Makefile"
    agent_example = RACINE / ".env.agent.example"
    guide = RACINE / "GUIDE_EXPLOITATION.md"
    print(f"Arbre sondé : {RACINE}")

    recette = extraire_recette(makefile, "cgroup-setup")

    # 1. ROOT — PIPELINE_CGROUP_ROOT honoré par la recette ?
    constat(
        "ROOT",
        "PIPELINE_CGROUP_ROOT" not in recette,
        "la recette ignore PIPELINE_CGROUP_ROOT (racine en dur) : le message ne "
        "peut pas citer la racine fautive réelle du code (cgroups.configured_root)",
    )

    with tempfile.TemporaryDirectory(prefix="repro-lot98-") as tmp:
        tmp_path = Path(tmp)

        # 2. V1 — un hôte cgroup v1 est-il nommé ?
        fake_v1 = tmp_path / "v1"
        for hierarchie in ("memory", "pids", "systemd"):
            (fake_v1 / hierarchie).mkdir(parents=True)
        cwd_v1 = tmp_path / "exec-v1"
        cwd_v1.mkdir()
        r = exec_recette(vers_shell(recette, str(fake_v1)), str(fake_v1), cwd_v1)
        stderr = r.stderr
        constat(
            "V1",
            "cgroup v1" not in stderr or "PIPELINE_CGROUP_REQUIRED" not in stderr,
            f"exit={r.returncode} stderr={stderr.strip()[:220]!r} — le cas cgroup v1 "
            "n'est pas détecté ni nommé avec son issue (hôte v2 ou opt-out tracé)",
        )
        if r.returncode == 0 or r.returncode > 1:
            print(f"[GARDE] exécution v1 : exit {r.returncode} inattendu (attendu 1, échec fermé)")

        # 3. VIDE — la branche générique nomme-t-elle l'opt-out ?
        fake_vide = tmp_path / "vide"
        fake_vide.mkdir()
        cwd_vide = tmp_path / "exec-vide"
        cwd_vide.mkdir()
        r = exec_recette(vers_shell(recette, str(fake_vide)), str(fake_vide), cwd_vide)
        stderr = r.stderr
        constat(
            "VIDE",
            "PIPELINE_CGROUP_REQUIRED" not in stderr,
            f"exit={r.returncode} stderr={stderr.strip()[:220]!r} — la branche "
            "générique renvoie à la doc sans nommer la sortie de secours",
        )

    # 4. EXAMPLE — l'opt-out est-il documenté dans .env.agent.example ?
    texte_example = agent_example.read_text(encoding="utf-8") if agent_example.is_file() else ""
    constat(
        "EXAMPLE",
        "PIPELINE_CGROUP_REQUIRED" not in texte_example,
        ".env.agent.example (le fichier que l'opérateur recopie) ne documente pas "
        "PIPELINE_CGROUP_REQUIRED=false",
    )

    # 5. GUIDE — une entrée § 7 pour ce cas ?
    texte_guide = guide.read_text(encoding="utf-8") if guide.is_file() else ""
    section7 = texte_guide.split("## 7. Dépannage rapide", 1)[-1].split("## 8.", 1)[0]
    constat(
        "GUIDE",
        "hôte cgroup v1 détecté" not in section7,
        "GUIDE_EXPLOITATION.md § 7 : pas d'entrée « make cgroup-setup échoue "
        "cgroup v2 indisponible / hôte cgroup v1 détecté »",
    )

    n = len(DEFAUTS)
    print(f"\n{'⭕' if n else '✅'} {n}/5 défauts prouvés sur l'état sondé ({RACINE})")
    return 1 if n else 0


if __name__ == "__main__":
    raise SystemExit(main())
