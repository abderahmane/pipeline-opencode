"""Lot 114 — la preuve de l'attach lit la config résolue AVEC le profil activé.

Constat (runner GitHub, premier cycle réel du lot 113) : l'étape « Preuve de
l'attach cgroup réel » ferme le run en 0 s — « Traceback (most recent call
last): File \"<string>\", line 3, in <module> KeyError: 'pipeline' » — avant
TOUT diagnostic. Cause racine : le service `pipeline` est déclaré sous
`profiles: [run]` dans docker-compose.egress.yml (pour que `up` ne démarre que
le proxy), et « docker compose config » n'inclut PAS les services à profiles
tant que le profil n'est pas activé — contrairement à « run », qui active
automatiquement le profil du service ciblé (les `run --rm pipeline` réels des
lots 110-112 atteignaient bien la sonde, preuve in situ). La config résolue ne
contenait donc que `egress-proxy` : `json.load(...)['services']['pipeline']`
explosait en KeyError brut, sans cause nommée ni remède.

Correctifs verrouillés ici (tous hermétiques : le bloc Python EMBARQUÉ du
workflow est extrait POUR DE VRAI du YAML, déséchappé comme le ferait bash
dans la chaîne double-quotée de `python3 -c \"...\"`, puis EXÉCUTÉ sur des
config résolues représentatives — AUCUNE dépendance à docker, root, sudo ni
réseau) :
  1. le workflow résout la config avec le profil activé EXPLICITEMENT
     (`docker compose -f docker-compose.egress.yml --profile run config
     --format json`) — le même modèle que les étapes `run --rm pipeline`
     d'aval, qui l'activent automatiquement ;
  2. le bloc Python du maillon 1 NOMME ses échecs sur stderr (JSON invalide ou
     service `pipeline` absent, avec la liste des services vus et le remède
     `--profile run`) et ne laisse plus jamais un KeyError brut — stderr et
     non stdout : la sortie du bloc est capturée par `LUS=$(...)`, tout
     diagnostic sur stdout serait avalé (le traceback du constat, lui, était
     visible parce que python écrit ses exceptions sur stderr) ;
  3. le remède du maillon 2 imprime la commande EXACTE à copier
     (`docker info --format \"{{.CgroupDriver}} {{.CgroupVersion}}\"`) — le
     lot 113 en tronquait la moitié (`{.CgroupVersion}`) : une accolade rendue
     manquante par la règle d'échappement des f-strings ;
  4. les contrats lot 112/113 restent intacts (diagnostics du constat,
     opt-out interdit, ordre des maillons).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "pipeline.yml"
COMPOSE_EGRESS = ROOT / "docker-compose.egress.yml"

MARQUEUR = 'python3 -c "'


def texte_workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def texte_pas_preuve() -> str:
    """Le corps de l'étape de preuve (du nom jusqu'au pas suivant)."""
    texte = texte_workflow()
    debut = texte.index("Preuve de l'attach cgroup réel")
    fin = texte.find("\n      - name:", debut)
    return texte[debut:fin]


def debash(corps: str) -> str:
    """Simule le déséchappement bash d'une chaîne double-quotée.

    Dans `python3 -c \"...\"`, bash transforme `\\\"` en `\"` : le source
    python réel ne contient jamais les backslashes d'échappement du YAML.
    """
    return corps.replace('\\"', '"')


def blocs_python(script: str) -> list[str]:
    """Les corps python embarqués du pas (moule du valideur lot 113).

    Le texte brut du YAML porte l'indentation du scalaire `run: |` : le corps
    est DÉDENTÉ (textwrap.dedent) pour compiler/exécuter le source exact que
    python3 reçoit au run.
    """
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
        # Bloc multi-lignes : corps jusqu'à la ligne de fermeture (dont le
        # contenu strip COMMENCE par un guillemet : `" "$CFG"); then` …).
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


def bloc_maillon_1() -> str:
    return blocs_python(texte_pas_preuve())[0]


def bloc_maillon_2() -> str:
    return blocs_python(texte_pas_preuve())[1]


def executer_bloc(corps: str, contenu_fichier: str) -> subprocess.CompletedProcess[str]:
    """Exécute le corps embarqué POUR DE VRAI avec un fichier config donné."""
    with tempfile.TemporaryDirectory() as tmp:
        chemin = Path(tmp) / "config-resolue.json"
        chemin.write_text(contenu_fichier, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-c", corps, str(chemin)],
            capture_output=True,
            text=True,
            timeout=30,
        )


# --- 1. La cause : le service est gated derrière le profil « run » ----------------


def test_compose_declare_pipeline_sous_profil_run():
    """Ancre du constat : le service `pipeline` est sous profiles: [run] —
    « docker compose config » sans profil activé l'EXCLUT de la config
    résolue (contrairement à « run », qui active le profil du service ciblé)."""
    texte = COMPOSE_EGRESS.read_text(encoding="utf-8")
    suite = texte[texte.index("  pipeline:"):]
    bloc = suite[: suite.index("\nnetworks:")]
    assert "profiles: [run]" in bloc, "le service pipeline doit rester sous profiles: [run] (contrat compose)"
    assert "cgroup_parent:" in bloc, "la preuve lit cgroup_parent sur CE service"


# --- 2. Le maillon 1 résout AVEC le profil activé ---------------------------------


def test_workflow_resout_la_config_avec_le_profil_run():
    """La résolution active EXPLICITEMENT le profil : `--profile run` entre
    `-f` et `config` — sinon la config résolue exclut le service pipeline et
    la preuve meurt avant tout diagnostic (constat lot 113)."""
    pas = texte_pas_preuve()
    assert (
        "docker compose -f docker-compose.egress.yml --profile run config --format json" in pas
    ), "la résolution doit activer le profil run explicitement"
    # Aucune résolution SANS profil ne subsiste ailleurs dans le workflow.
    for ligne in texte_workflow().splitlines():
        if "config --format json" in ligne:
            assert "--profile run" in ligne, f"résolution sans profil activé : {ligne.strip()}"


def test_ordre_des_maillons_conserve():
    """La résolution (maillon 1) reste AVANT le conteneur de sonde (maillon 2)
    — l'alignement est vérifié avant de dépenser un conteneur."""
    texte = texte_workflow()
    resolution = texte.index("--profile run config --format json")
    sonde = texte.index("run --rm --no-deps pipeline")
    assert resolution < sonde, "la résolution profilée doit précéder la sonde"


# --- 3. Plus jamais un KeyError brut : échecs NOMMÉS sur stderr --------------------


def test_plus_aucun_acces_brut_services_pipeline():
    """Le littéral vulnérable est GONE : l'accès direct
    `['services']['pipeline']` est remplacé par une garde nommée qui liste les
    services vus et le remède — le constat ne peut plus se reproduire muet."""
    pas = texte_pas_preuve()
    assert "['services']['pipeline']" not in pas, "l'accès direct qui a produit le KeyError brut doit disparaître"
    assert "'pipeline' not in services" in pas, "garde nommée sur l'absence du service"
    assert "services vus : " in pas, "l'erreur liste les services réellement vus"
    assert "--profile run ;" in pas, "le remède nomme le profil à activer"
    assert "Preuve interrompue AVANT tout diagnostic" in pas, "le shell nomme l'interruption"


def test_les_diagnostics_passent_par_stderr_pas_par_stdout_capture():
    """La sortie du bloc est capturée par LUS=$(...) : tout diagnostic sur
    stdout serait AVALÉ — les ::error:: du bloc partent sur stderr (le
    traceback du constat était visible précisément parce que python écrit ses
    exceptions sur stderr)."""
    corps = bloc_maillon_1()
    assert "file=sys.stderr" in corps, "les diagnostics nommés doivent sortir sur stderr"
    # Les deux seuls print stdout restants portent PARENT et MONTAGE.
    lignes_stdout = [li for li in corps.splitlines() if li.strip().startswith("print(") and "sys.stderr" not in li]
    assert len(lignes_stdout) == 2, "stdout ne porte que les deux valeurs lues (parent, montage)"


def test_bloc_service_absent_nomme_le_defaut_sans_traceback():
    """EXÉCUTION RÉELLE sur la situation EXACTE du constat : la config résolue
    ne contient que egress-proxy (pipeline exclu par profiles) — le bloc
    refuse avec la cause, les services vus et le remède, sans KeyError ni
    traceback, et stdout reste vide (rien d'avalé dans LUS)."""
    config_sans_pipeline = json.dumps(
        {
            "name": "opencode-pipeline",
            "services": {"egress-proxy": {"image": "opencode-egress-proxy"}},
        }
    )
    r = executer_bloc(bloc_maillon_1(), config_sans_pipeline)
    assert r.returncode != 0, "l'absence du service doit refuser la preuve"
    assert r.returncode != 1, "code 2 réservé : l'échec de lecture est distinct des refus shell/maillon 2"
    assert "ABSENT de la config résolue" in r.stderr
    assert "services vus : egress-proxy" in r.stderr, "la liste des services vus remplace le KeyError muet"
    assert "--profile run" in r.stderr, "le remède est nommé"
    assert "Traceback" not in r.stderr and "KeyError" not in r.stderr, "plus jamais un échec brut"
    assert r.stdout == "", "aucun diagnostic sur stdout (il serait avalé par LUS=$(...))"


def test_bloc_json_invalide_nomme_le_defaut_sans_traceback():
    """EXÉCUTION RÉELLE sur un JSON invalide (config qui aurait échoué à
    moitié) — erreur nommée, pas de traceback brut."""
    r = executer_bloc(bloc_maillon_1(), "{pas du json")
    assert r.returncode != 0
    assert "n'a pas produit de JSON lisible" in r.stderr
    assert "Traceback" not in r.stderr, "plus jamais un échec brut"


def test_bloc_config_resolue_lie_les_deux_valeurs():
    """EXÉCUTION RÉELLE sur une config résolue complète et alignée — le bloc
    sort exactement deux lignes (cgroup_parent, montage) que le shell compare
    : le chemin du maillon de succès est intact."""
    config = json.dumps(
        {
            "services": {
                "pipeline": {
                    "cgroup_parent": "opencode-agent.slice",
                    "volumes": [
                        {
                            "source": "/sys/fs/cgroup/opencode-agent.slice",
                            "target": "/sys/fs/cgroup",
                        }
                    ],
                }
            }
        }
    )
    r = executer_bloc(bloc_maillon_1(), config)
    assert r.returncode == 0, f"le bloc doit réussir sur une config alignée : {r.stderr}"
    assert r.stdout == "opencode-agent.slice\n/sys/fs/cgroup/opencode-agent.slice\n"
    assert r.stderr == "", "aucun diagnostic superflu sur le chemin de succès"


# --- 4. Le remède du maillon 2 imprime la commande EXACTE --------------------------


def test_remede_placement_imprime_la_commande_docker_info_exacte():
    """Le lot 113 tronquait le remède imprimé : la règle d'échappement des
    f-strings (`{{` → `{`) rendait `{.CgroupVersion}` au lieu de
    `{{.CgroupVersion}}` — la commande à copier était cassée. Le rendu réel
    (règle des f-strings appliquée au littéral du workflow) vaut maintenant la
    commande complète, copiable telle quelle."""
    pas = texte_pas_preuve()
    corps = debash(blocs_python(pas)[1])
    compile(corps, "<lot114 maillon 2>", "exec")
    i = corps.index("ECHEC PLACEMENT")
    segment = corps[i: corps.index('")', i) + 1]
    depart = segment.index('docker info --format "')
    brut = segment[depart + len('docker info --format "'): segment.index('"', depart + len('docker info --format "'))]
    rendu = brut.replace("{{", "{").replace("}}", "}")
    assert rendu == "{{.CgroupDriver}} {{.CgroupVersion}}", (
        f"le remède imprimé doit être copiable tel quel, rendu actuel : {rendu}"
    )


# --- 5. Contrats lot 112/113 intacts ------------------------------------------------


def test_contrats_lot112_113_intacts():
    """Le correctif ne retire rien : diagnostics du constat conservés,
    opt-out toujours interdit, le maillon 2 garde son exit 3 nommé."""
    texte = texte_workflow()
    code = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED=false" not in code, "aucun opt-out silencieux, toujours"
    assert "Attach cgroup impossible dans les conditions du conteneur" in texte
    assert "docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'" in texte
    assert "CGROUP_DELEGUE désignent le MÊME sous-arbre" in texte
    assert "cat /proc/1/cgroup" in texte
    assert "raise SystemExit(3)" in texte, "l'échec de placement reste nommé exit 3"
