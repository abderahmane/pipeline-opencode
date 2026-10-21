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
workflow est extrait POUR DE VRAI du YAML, puis EXÉCUTÉ sur des config
résolues représentatives — AUCUNE dépendance à docker, root, sudo ni réseau) :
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

Lot 117 (fusion sur la base lot 115 de l'opérateur — la forme hérédoc est
celle du fichier GitHub corrigé avec Copilot ; les fermetures associées ont
été prouvées une première fois au lot 116 de l'atelier) : les DEUX blocs
python de la preuve passent du `python3 -c \"...\"` en double guillemets
(échappements shell/f-string fragiles) à des HEREDOCS quotés —
`python3 - \"$CFG\" << 'PYCONFIG'` côté hôte, et côté conteneur
`run --rm --no-deps -T -e PARENT_ATTENDU=... pipeline python3 - << 'PYPREUVE'`
(stdin, sans TTY, la valeur attendue passe par l'ENVIRONNEMENT). L'extraction
s'adapte au hérédoc : délimiteur quoté = AUCUN déséchappement bash, le source
extrait EST le source exécuté. Le maillon 2 imprime TOUS ses diagnostics
AVANT les verdicts PAR MAILLON (exit 3 = placement, exit 4 = possession
montage lot 115, exit 1 = attach) et le SHELL imprime diagnostics_hote() sur
tout échec avant l'annotation ::error:: nommée par maillon.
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


def texte_workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def texte_pas_preuve() -> str:
    """Le corps de l'étape de preuve (du nom jusqu'au pas suivant)."""
    texte = texte_workflow()
    debut = texte.index("Preuve de l'attach cgroup réel")
    fin = texte.find("\n      - name:", debut)
    return texte[debut:fin]


def bloc_heredoc(pas: str, nom: str) -> str:
    """Le corps python d'un hérédoc QUOTÉ du pas (moule lot 116).

    `python3 ... << 'NOM'` : délimiteur quoté — bash ne déséchappe RIEN, le
    corps du YAML EST le source exécuté. L'indentation commune du scalaire
    `run: |` (les lignes vides exceptées, ignorées par dedent) est retirée
    comme le ferait YAML : le résultat compile/commence à la colonne 0.
    """
    marqueur = f"<< '{nom}'"
    debut = pas.index(marqueur)
    debut = pas.index("\n", debut) + 1
    fin = pas.index(f"\n          {nom}\n", debut)
    corps = pas[debut:fin]
    assert corps.strip(), f"hérédoc {nom} vide"
    return textwrap.dedent(corps)


def bloc_maillon_1() -> str:
    return bloc_heredoc(texte_pas_preuve(), "PYCONFIG")


def bloc_maillon_2() -> str:
    return bloc_heredoc(texte_pas_preuve(), "PYPREUVE")


def executer_bloc(corps: str, contenu_fichier: str) -> subprocess.CompletedProcess[str]:
    """Exécute le corps embarqué POUR DE VRAI avec un fichier config donné.

    Même plomberie que le run réel : le chemin du fichier est argv[1]
    (`python3 - \"$CFG\" << 'PYCONFIG'` — programme par stdin, argument par
    argv), la sortie est capturée (stdout avalé par LUS=$(...), stderr visible).
    """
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
    — l'alignement est vérifié avant de dépenser un conteneur. (Lot 116 : la
    sonde passe par `run --rm --no-deps -T` — stdin hérédoc, sans TTY — et la
    valeur attendue atteint le conteneur PAR L'ENVIRONNEMENT, jamais
    interpolée dans le source python.)"""
    texte = texte_workflow()
    resolution = texte.index("--profile run config --format json")
    sonde = texte.index("run --rm --no-deps -T")
    assert resolution < sonde, "la résolution profilée doit précéder la sonde"
    segment = texte[sonde: texte.index("PYPREUVE", sonde)]
    assert '-e PARENT_ATTENDU="$PARENT"' in segment, (
        "la valeur attendue passe par l'environnement du conteneur (plus aucun "
        "échappement shell/f-string dans le source)"
    )
    assert "-T" in segment.split("pipeline")[0], "stdin hérédoc : run sans TTY"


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
    # Lot 116 : le remède est COMPLET — aucun artefact de troncature (le
    # correctif tiers portait « la preuve app[...] », copié-collé coupé).
    assert "la preuve app[...]" not in pas and "[...]" not in pas, (
        "message de remède tronqué : un artefact de copie illisible n'a pas sa "
        "place dans un diagnostic destiné à l'opérateur"
    )
    assert "peut-être été renommé" in pas, "la fin du remède (renommage possible) est lisible"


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


# --- 4. Le remède : diagnostics hôte imprimés, commande copiable -------------------


def test_remede_placement_imprime_la_commande_docker_info_exacte():
    """Le lot 113 tronquait le remède imprimé ; le lot 114 verrouillait la
    commande copiable dans le message du maillon 2. Lot 116 : le remède vit
    dans diagnostics_hote() (shell) — appelé sur TOUT échec de la sonde AVANT
    l'annotation ::error:: — et la commande docker info y est COPIABLE TELLE
    QUEL (chaîne shell simple-quotée : plus aucune règle d'échappement f-string
    en jeu). Le corps du maillon 2 doit en outre COMPILER tel qu'exécuté."""
    pas = texte_pas_preuve()
    compile(bloc_maillon_2(), "<lot116 maillon 2>", "exec")
    corps_diagnostique = pas[pas.index("diagnostics_hote() {"): pas.index('echo "::endgroup::"')]
    commande = "docker info --format 'pilote={{.CgroupDriver}} version={{.CgroupVersion}}'"
    assert commande in corps_diagnostique, (
        "la commande affichée doit être copiable telle quelle (chaîne shell "
        f"simple-quotée, aucun échappement en jeu) — attendu : {commande}"
    )
    # Appelé sur le chemin d'échec, avant les annotations nommées par maillon.
    fin_sonde = pas.index("PYPREUVE\n")
    suite = pas[fin_sonde:]
    assert "diagnostics_hote" in suite.split("case \"$code\" in")[0], (
        "diagnostics_hote est appelé AVANT le verdict par maillon (branche else)"
    )
    assert suite.index("diagnostics_hote") < suite.index("::error::Attach cgroup impossible"), (
        "diagnostics_hote doit être appelé AVANT l'annotation ::error::"
    )


# --- 5. Contrats lot 112/113 intacts ------------------------------------------------


def test_contrats_lot112_113_intacts():
    """Le correctif ne retire rien : diagnostics du constat conservés,
    opt-out toujours interdit, le maillon 2 garde son code de placement nommé
    (exit 3 — forme PAR MAILLON lot 117 : placement 3 → possession 4 → attach 1)."""
    texte = texte_workflow()
    code = "\n".join(ligne for ligne in texte.splitlines() if not ligne.strip().startswith("#"))
    assert "PIPELINE_CGROUP_REQUIRED=false" not in code, "aucun opt-out silencieux, toujours"
    assert "Attach cgroup impossible dans les conditions du conteneur" in texte
    assert "docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'" in texte
    assert "CGROUP_DELEGUE désignent le MÊME sous-arbre" in texte
    assert "cat /proc/1/cgroup" in texte
    assert "raise SystemExit(3)" in texte, "l'échec de placement reste nommé exit 3 (par maillon)"
