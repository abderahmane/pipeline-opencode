#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 114 : la preuve lit la config résolue AVEC le
profil activé) — état lot 113.

DÉFAUT (constat opérateur — runner GitHub, premier cycle réel du lot 113 :
l'étape « Preuve de l'attach cgroup réel » ferme le run en 0 s — « Traceback
(most recent call last): File \"<string>\", line 3, in <module> KeyError:
'pipeline' ») : le maillon 1 (ALIGNEMENT) résout la config par
`docker compose config --format json` SANS activer le profil — or le service
`pipeline` est déclaré sous `profiles: [run]` dans docker-compose.egress.yml
(pour que « up » ne démarre que le proxy) et « docker compose config »
n'inclut PAS les services à profiles tant que le profil n'est pas activé,
contrairement à « run » qui active automatiquement le profil du service ciblé
(les `run --rm pipeline` réels des lots 110-112 atteignaient bien la sonde).
La config résolue ne contenait que `egress-proxy` : le bloc Python embarqué
explosait en KeyError BRUT (traceback muet sur sa cause, aucun diagnostic,
aucun remède) AVANT le maillon 2 et la sonde readiness().

Fermeture (lot 114) : la résolution active EXPLICITEMENT le profil
(`--profile run`) — le même modèle que les étapes `run --rm pipeline` d'aval —
et le bloc Python NOMME ses échecs sur stderr (JSON invalide ou service absent,
services vus + remède) au lieu d'un KeyError brut ; le remède du maillon 2
imprime la commande `docker info --format` EXACTE (le lot 113 en tronquait la
moitié : `{.CgroupVersion}` au lieu de `{{.CgroupVersion}}`, règle
d'échappement des f-strings). L'invariant est intact : filet obligatoire,
échec fermé, PIPELINE_CGROUP_REQUIRED=true par défaut, aucun opt-out
silencieux.

Prouve les 3 manques de l'état lot 113 (le mécanisme testé est TOUJOURS lu
POUR DE VRAI du dépôt pointé — le bloc Python embarqué du workflow y est
extrait, déséchappé comme le ferait bash dans la chaîne double-quotée de
`python3 -c \"...\"`, puis EXÉCUTÉ pour de vrai) :
  1. CONFIG-SANS-PROFIL — la résolution `config --format json` n'active pas
     `profiles: [run]` alors que le service lu est gated derrière ce profil :
     la config résolue exclut le service que la preuve lit.
  2. KEYERROR-BRUT — sur la situation EXACTE du constat (config résolue sans
     `pipeline`, telle que compose la produit sans profil), le bloc embarqué
     meurt en traceback KeyError sans cause nommée, sans services vus, sans
     remède.
  3. REMÈDE-TRONQUÉ — le remède imprimé par « ECHEC PLACEMENT » rend
     `{.CgroupVersion}` au lieu de `{{.CgroupVersion}}` (règle `{{` → `{` des
     f-strings) : la commande à copier est cassée.

Exécution : python3 scripts/repro_lot114_preuve_profile_run.py
            [racine] (défaut : la racine du dépôt contenant ce script, ou
            REPRO_ROOT)
Sortie :    N/3 défauts prouvés — attendu 3/3 AVANT correctif (état lot
            113), 0/3 APRÈS. Exit 1 tant qu'un défaut subsiste.

Contrôles : lecture seule + mécanismes réels (bloc embarqué exécuté dans un
sous-processus sur un fichier temporaire) — AUCUNE dépendance à root, docker,
sudo ni réseau.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

RACINE = Path(
    sys.argv[1] if len(sys.argv) > 1 else os.environ.get("REPRO_ROOT", Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []

MARQUEUR = 'python3 -c "'


def constat(id_: str, present: bool, preuve: str) -> None:
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[OK]     {id_} : fermé")


def lire(chemin: str) -> str:
    return (RACINE / chemin).read_text(encoding="utf-8")


def debash(corps: str) -> str:
    """Simule le déséchappement bash de la chaîne double-quotée (`\\\"` → `\"`)."""
    return corps.replace('\\"', '"')


def pas_preuve(workflow: str) -> str:
    debut = workflow.index("Preuve de l'attach cgroup réel")
    fin = workflow.find("\n      - name:", debut)
    return workflow[debut:fin]


def bloc_heredoc(pas: str, nom: str) -> str:
    """Lot 116 : le bloc passe par un hérédoc QUOTÉ (stdin) — délimiteur
    quoté, aucun déséchappement bash, le corps YAML EST le source exécuté."""
    marqueur = f"<< '{nom}'"
    debut = pas.index(marqueur)
    debut = pas.index("\n", debut) + 1
    fin = pas.index(f"\n          {nom}\n", debut)
    return textwrap.dedent(pas[debut:fin])


def blocs_python(script: str) -> list[str]:
    blocs: list[str] = []
    lignes = script.splitlines()
    i = 0
    while i < len(lignes):
        ligne = lignes[i]
        pos = ligne.find(MARQUEUR)
        if pos < 0:
            i += 1
            continue
        reste = ligne[pos + len(MARQUEUR):]
        if '"' in reste:
            corps = reste[: reste.index('"')]
            if corps.strip():
                blocs.append(debash(corps))
            i += 1
            continue
        corps: list[str] = []
        j = i + 1
        while j < len(lignes):
            contenu = lignes[j].strip()
            if contenu.startswith('"') or contenu.endswith('"; then'):
                break
            corps.append(lignes[j])
            j += 1
        # La ligne vide qui suit `python3 -c "` fait partie du source réel
        # (les numéros de ligne des tracebacks correspondent au run).
        blocs.append(textwrap.dedent(debash("\n" + "\n".join(corps))))
        i = j + 1 if j < len(lignes) else j
    return blocs


def exec_bloc(corps: str, contenu: str) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as tmp:
        chemin = Path(tmp) / "config-resolue.json"
        chemin.write_text(contenu, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-c", corps, str(chemin)],
            capture_output=True,
            text=True,
            timeout=30,
        )


def bloc_maillon(pas: str, numero: int) -> str:
    """Le bloc du maillon demandé, quelle que soit la FORME de l'arbre :
    hérédoc quoté (lot 116+) ou `python3 -c "…"` (lots 113-114) — le repro
    reste fidèle sur les états antérieurs."""
    if numero == 1:
        try:
            return bloc_heredoc(pas, "PYCONFIG")
        except ValueError:
            return blocs_python(pas)[0]
    try:
        return bloc_heredoc(pas, "PYPREUVE")
    except ValueError:
        return blocs_python(pas)[1]


def main() -> int:
    workflow = lire(".github/workflows/pipeline.yml")
    compose = lire("docker-compose.egress.yml")
    pas = pas_preuve(workflow)

    # 1. CONFIG-SANS-PROFIL --------------------------------------------------
    service = compose[compose.index("  pipeline:"):]
    bloc_service = service[: service.index("\nnetworks:")]
    gated = "profiles: [run]" in bloc_service
    resout_sans_profil = "config --format json" in workflow and "--profile run" not in workflow
    constat(
        "CONFIG-SANS-PROFIL",
        gated and resout_sans_profil,
        "le service `pipeline` est déclaré sous profiles: [run] et la "
        "résolution `docker compose config --format json` n'active AUCUN "
        "profil : « config » n'inclut pas les services à profiles tant que le "
        "profil n'est pas activé (contrairement à « run », qui active le "
        "profil du service ciblé) — la config résolue ne contient pas le "
        "service que la preuve lit",
    )

    # 2. KEYERROR-BRUT ---------------------------------------------------------
    bloc = bloc_maillon(pas, 1)
    sans_pipeline = '{"name": "opencode-pipeline", "services": {"egress-proxy": {"image": "opencode-egress-proxy"}}}'
    r = exec_bloc(bloc, sans_pipeline)
    brut = r.returncode != 0 and ("KeyError" in r.stderr or "Traceback" in r.stderr)
    nomme = "ABSENT de la config résolue" in r.stderr and "services vus" in r.stderr and "--profile run" in r.stderr
    constat(
        "KEYERROR-BRUT",
        brut or not nomme,
        f"sur la config résolue SANS « pipeline » (situation exacte du "
        f"constat : exit {r.returncode}, stderr « {r.stderr.strip()[:90]}… ») "
        "le bloc embarqué meurt en traceback KeyError brut — ni la cause "
        "(service exclu par profiles), ni les services vus, ni le remède "
        "(--profile run)",
    )

    # 3. REMÈDE-TRONQUÉ ---------------------------------------------------------
    # Lot 116 : le remède copiable vit dans diagnostics_hote() (SHELL, chaîne
    # simple-quotée — plus aucune règle d'échappement f-string en jeu) ; sur
    # les états ANTÉRIEURS (lots 113-114) il vit dans le message du maillon 2
    # (f-string double-quotée — vulnérable à la règle `{{` → `{`). Le défaut
    # est prouvé si AUCUNE des deux formes ne rend la commande exacte.
    exacte_hote = "docker info --format 'pilote={{.CgroupDriver}} version={{.CgroupVersion}}'" in pas
    rendu = ""
    bloc2 = bloc_maillon(pas, 2)
    if "ECHEC PLACEMENT" in bloc2:
        i = bloc2.index("ECHEC PLACEMENT")
        suite = bloc2[i:]
        if 'docker info --format "' in suite and '")' in suite:
            segment = suite[: suite.index('")', suite.index('docker info --format "')) + 2]
            depart = segment.index('docker info --format "')
            brut_remede = segment[depart + len('docker info --format "') : segment.index('"', depart + len('docker info --format "'))]
            rendu = brut_remede.replace("{{", "{").replace("}}", "}")
    remede_exact = exacte_hote or rendu == "{{.CgroupDriver}} {{.CgroupVersion}}"
    constat(
        "REMÈDE-TRONQUÉ",
        not remede_exact,
        f"la commande diagnostic n'est copiable nulle part : diagnostics_hote "
        f"absent ou incorrect (exacte_hote={exacte_hote}) et le message « ECHEC "
        f"PLACEMENT » rend « docker info --format \"{rendu or '(absent)'}\" » "
        "— la règle d'échappement des f-strings (`{{` → `{`) a mangé une "
        "accolade : la commande à copier est cassée",
    )

    print(f"\n{len(DEFAUTS)}/3 défauts prouvés")
    return 1 if DEFAUTS else 0


if __name__ == "__main__":
    sys.exit(main())
