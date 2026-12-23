"""Lot 108 — le cache GHA reçoit ses variables d'environnement, et la sonde
GitLab avale les gros corps.

DÉFAUT 1 (cache GHA inopérant, job `smoke` de ci.yml) : le build lance
`docker buildx build --cache-from type=gha --cache-to type=gha,...` dans une
étape `run` — or le backend gha lit son jeton et son URL dans
ACTIONS_RUNTIME_TOKEN et ACTIONS_RESULTS_URL (repli ACTIONS_CACHE_URL),
variables que le runner n'expose qu'aux actions JavaScript, jamais aux
étapes `run` (doc Docker : « If you invoke the docker buildx command
manually from an inline step, then the variables must be manually exposed »).
Sans elles, le cache est inopérant et `ignore-error=true` masque l'échec
d'écriture : job vert, zéro gain — les tests lot 106 ne lisaient que le
TEXTE de la commande. Correctif : une étape AVANT le build, action
OFFICIELLE github-script épinglée comme checkout, exporte les trois
variables vers GITHUB_ENV — le jeton MASQUÉ d'abord (setSecret avant
exportVariable) ; le diagnostic final (if: always()) dit « présent » ou
« absent » sans jamais imprimer leur valeur ; ces variables de cache ne sont
exportées QUE dans le job smoke (pipeline.yml et le job test n'en ont pas
besoin).

DÉFAUT 2 (sonde et gros corps, pipeline.yml id: sonde) : la réponse GitLab
passait au filtre python par variable d'environnement — plafonnée à
131 072 octets à l'exec ; au-delà (~128 Ko : 100 issues avec descriptions
complètes, per_page=100) : « python3: Argument list too long », l'étape
meurt sous bash -e, le job horaire devient rouge et ne lance rien (mesures :
85 Ko → true, 155 Ko → ÉCHEC, 305 Ko → ÉCHEC). Correctif minimal : le
builtin `printf '%s'` (non soumis au plafond) écrit la réponse dans un
fichier mktemp (droits 600) supprimé par `trap ... EXIT`, et seul le CHEMIN
passe au filtre (REPONSE_FICHIER). Invariants intouchés : le heredoc reste
le SEUL contenu du stdin du filtre, le jeton ne transite que par l'en-tête
PRIVATE-TOKEN, « erreur d'API → run sauté », les sept cas lot 103, et le
faux curl des tests (le correctif ne change pas la façon dont curl rend le
corps). Fichier absent ou illisible : todo=false (échec fermé).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
from test_lot101_workflow_pipeline_env import _execute, _lire_workflow

REPO = Path(__file__).resolve().parent.parent
CI = REPO / ".github" / "workflows" / "ci.yml"
PIPELINE = REPO / ".github" / "workflows" / "pipeline.yml"
GUIDE = REPO / "GUIDE_EXPLOITATION.md"
README = REPO / "GUIDE_COMPLET.md"
LOTS = REPO / "LOTS.md"
ENV_DRIFT = REPO / "tests" / "test_env_drift.py"

BUILD_COMMAND_CI = (
    'make smoke BUILD_COMMAND="docker buildx build --builder opencode-ci '
    '--load --progress=plain --cache-from type=gha '
    '--cache-to type=gha,mode=max,ignore-error=true"'
)

VARIABLES = ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RESULTS_URL", "ACTIONS_CACHE_URL")
JETON = "glpat-sonde-jeton-de-preuve"

FAUX_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAUX_CURL_JOURNAL"
cat "$FAUX_CURL_CORPS"
"""


def _lire(chemin: Path) -> str:
    return chemin.read_text(encoding="utf-8")


def _corps_gros(cible: int, auteur: str, n_issues: int) -> str:
    """Corps GitLab simulé d'au moins `cible` octets : n_issues avec des
    descriptions complètes (la mesure opérateur : 100 issues complètes =
    ~305 Ko, per_page=100)."""
    enveloppe = [
        {"number": i, "author": {"username": auteur}, "title": f"tache #{i}", "description": ""}
        for i in range(1, n_issues + 1)
    ]
    remplissage = max(0, (cible - len(json.dumps(enveloppe))) // n_issues)
    for issue in enveloppe:
        issue["description"] = "x" * remplissage
    corps = json.dumps(enveloppe)
    while len(corps) < cible:  # ajustement fin (descriptif, pas contractuel)
        enveloppe[0]["description"] += "x"
        corps = json.dumps(enveloppe)
    return corps


# ------------------------------------------------- ci.yml : le bloc d'export


def _bloc_export(texte_ci: str) -> str:
    """Le `script:` de l'étape d'export (texte brut — le lecteur lot 102
    refuse bruyamment les flux `branches: [main]` de ci.yml : ici, motifs
    de texte, pattern lot 88)."""
    m = re.search(
        r"- name: Exporte les variables du cache GHA vers GITHUB_ENV \(lot 108\)\n"
        r"(?:        #[^\n]*\n)*"
        r"        uses: actions/github-script@v7\n"
        r"        with:\n"
        r"          script: \|\n"
        r"((?:            [^\n]*\n?)+)",
        texte_ci,
    )
    assert m, "étape d'export des variables du cache GHA attendue (github-script, avant le build)"
    return m.group(1)


def test_etape_export_avant_le_build_avec_les_trois_variables() -> None:
    """L'étape d'export existe dans le job smoke, AVANT l'étape de build,
    et cite les trois variables du backend gha (jeton, URL, repli)."""
    texte_ci = _lire(CI)
    bloc = _bloc_export(texte_ci)
    for nom in VARIABLES:
        assert nom in bloc, f"variable du cache attendue dans le script d'export : {nom}"
    idx_export = texte_ci.find("Exporte les variables du cache GHA")
    idx_build = texte_ci.find(BUILD_COMMAND_CI)
    assert idx_build != -1, "l'étape de build via BUILD_COMMAND attendue"
    assert idx_export < idx_build, "l'export doit PRÉCÉDER le build (sinon il ne sert ce build)"
    assert "core.exportVariable" in bloc, "l'export passe par core.exportVariable (GITHUB_ENV)"


def test_jeton_masque_avant_export() -> None:
    """Le jeton de cache est MASQUÉ (core.setSecret) AVANT son export —
    GitHub biffe ainsi toute fuite accidentelle de sa valeur dans les logs ;
    l'ordre inverse laisserait une fenêtre muette."""
    bloc = _bloc_export(_lire(CI))
    idx_secret = bloc.find("core.setSecret")
    idx_export = bloc.find("core.exportVariable")
    assert idx_secret != -1, "core.setSecret attendu pour le jeton de cache"
    assert idx_export != -1, "core.exportVariable attendu"
    assert idx_secret < idx_export, "le masquage doit PRÉCÉDER l'export"
    assert 'nom === "ACTIONS_RUNTIME_TOKEN"' in bloc, (
        "le masquage est conditionné au jeton de cache (pas aux URL)"
    )


def test_action_officielle_epinglee_aucune_tierce() -> None:
    """L'étape d'export utilise l'action OFFICIELLE actions/github-script,
    épinglée de la même façon que les autres actions du dépôt (tag major) —
    aucune action tierce n'entre dans les workflows."""
    texte_ci = _lire(CI)
    assert "uses: actions/github-script@v7" in texte_ci, (
        "action officielle github-script épinglée (tag major, comme checkout@v4)"
    )
    assert "uses: actions/checkout@v4" in texte_ci, "checkout inchangé"
    uses_ci = set(re.findall(r"uses:\s*(\S+)", texte_ci))
    assert uses_ci == {"actions/checkout@v4", "actions/github-script@v7"}, (
        f"aucune autre action dans ci.yml : {sorted(uses_ci)}"
    )
    uses_pipeline = set(re.findall(r"uses:\s*(\S+)", _lire(PIPELINE)))
    assert uses_pipeline == {"actions/checkout@v4", "actions/upload-artifact@v4"}, (
        f"pipeline.yml inchangé : {sorted(uses_pipeline)}"
    )


def test_export_absent_de_pipeline_yml_et_du_job_test() -> None:
    """Les variables du cache ne sont exportées QUE dans le job smoke :
    pipeline.yml (sonde horaire, build froid assumé) et le job test
    (python:3.12-slim, aucun docker) n'en ont pas besoin."""
    texte_ci = _lire(CI)
    texte_pipeline = _lire(PIPELINE)
    assert "github-script" not in texte_pipeline, (
        "pipeline.yml ne doit PAS exporter les variables du cache"
    )
    for nom in VARIABLES:
        assert nom not in texte_pipeline, f"{nom} : absent de pipeline.yml"
    assert texte_ci.count("uses: actions/github-script") == 1, (
        "une seule étape github-script dans ci.yml : celle du job smoke"
    )
    idx_uses = texte_ci.find("uses: actions/github-script@v7")
    idx_smoke = texte_ci.find("\n  smoke:")
    idx_test = texte_ci.find("\n  test:")
    assert idx_test != -1 and idx_smoke != -1, "jobs test puis smoke attendus"
    assert idx_uses > idx_smoke > idx_test, "l'export vit dans le job smoke, pas dans le job test"


def test_diagnostic_dit_present_ou_absent_jamais_la_valeur() -> None:
    """Le « Diagnostic final » (if: always()) affiche la PRÉSENCE des deux
    variables du cache (lignes tolérantes || true) sans JAMAIS imprimer
    leur valeur : ni `echo "$ACTIONS_RUNTIME_TOKEN"`, ni une interpolation
    nue de la variable — seules les formes de test `[ -n "${VAR:-}" ]` ont
    le droit de la citer."""
    texte_ci = _lire(CI)
    m_diag = re.search(
        r"- name: Diagnostic final \(toujours — nomme la cause d'un échec\)\n"
        r"(?:        #[^\n]*\n)*"
        r"        if: always\(\)\n"
        r"        run: \|\n((?:          [^\n]*\n?)+)",
        texte_ci,
    )
    assert m_diag, "étape de diagnostic if: always() attendue"
    corps = m_diag.group(1)
    assert m_diag.start() > texte_ci.find(BUILD_COMMAND_CI), "le diagnostic suit le build"
    assert "présent" in corps and "absent" in corps, "présence « présent »/« absent » attendue"
    assert "ACTIONS_RUNTIME_TOKEN" in corps and "ACTIONS_RESULTS_URL" in corps, (
        "les deux variables du cache sont nommées dans le diagnostic"
    )
    assert corps.count("|| true") >= 2, "les lignes de présence sont tolérantes (|| true)"
    assert not re.search(r'echo "\$ACTIONS_(RUNTIME_TOKEN|RESULTS_URL)"', texte_ci), (
        "la valeur du jeton (ou de l'URL) n'est JAMAIS imprimée"
    )
    assert not re.search(r"\$\{ACTIONS_(RUNTIME_TOKEN|RESULTS_URL)\}", texte_ci), (
        "aucune interpolation nue de la valeur (seul le test -n \"${VAR:-}\" est permis)"
    )


def test_invariants_lot106_inchanges() -> None:
    """Non-régression : la commande du job smoke, le défaut local du
    Makefile, le timeout du job, le job test et pipeline.yml restent ce que
    le lot 106 (et les précédents) ont posé — le lot 108 ajoute une étape,
    il ne réécrit rien."""
    texte_ci = _lire(CI)
    assert BUILD_COMMAND_CI in texte_ci, "la commande cache GHA du job smoke inchangée"
    assert "timeout-minutes: ${{ fromJSON(vars.CI_SMOKE_TIMEOUT_MINUTES || '60') }}" in texte_ci, "timeout du job smoke inchangé"
    assert "pytest --tb=short -v" in texte_ci, "job test : pytest inchangé"
    assert "--require-hashes" in texte_ci, "job test : dépendances verrouillées"
    texte_pipeline = _lire(PIPELINE)
    assert BUILD_COMMAND_CI not in texte_pipeline, "pipeline.yml : build froid inchangé"
    makefile = _lire(REPO / "Makefile")
    assert re.search(
        r"^BUILD_COMMAND \?= DOCKER_BUILDKIT=1 docker build --progress=plain$",
        makefile,
        re.MULTILINE,
    ), "défaut local de BUILD_COMMAND inchangé"


def test_guide_section7_explique_le_pourquoi() -> None:
    """GUIDE § 7 : pourquoi l'étape d'export existe (variables non exposées
    aux étapes `run`), que le jeton de cache n'est exporté que dans le job
    smoke, et le cas de la sonde et des gros corps (correctif 2)."""
    guide = _lire(GUIDE)
    assert "lot 108" in guide, "GUIDE : le lot 108 est raconté"
    assert "131 072" in guide or "128 Ko" in guide, "GUIDE : le plafond exec est nommé"
    for motif in ("ACTIONS_RUNTIME_TOKEN", "ACTIONS_RESULTS_URL", "Argument list too long"):
        assert motif in guide, f"GUIDE : « {motif} » attendu (lot 108)"


# ------------------------------------------- pipeline.yml : la sonde (texte)


@pytest.fixture
def run_sonde() -> str:
    """Le `run` de l'étape id: sonde, extrait du vrai workflow (lecteur lot
    102 — aucune dépendance YAML, échec bruyant hors sous-ensemble)."""
    workflow = _lire_workflow(PIPELINE)
    sonde = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("id") == "sonde"]
    assert sonde, "étape id: sonde introuvable dans .github/workflows/pipeline.yml"
    return sonde[0]["run"]


def test_sonde_ecrit_la_reponse_dans_un_fichier_temporaire(run_sonde) -> None:
    """Correctif minimal : mktemp (droits 600 par défaut), trap EXIT,
    écriture par le builtin printf (non soumis au plafond exec), seul le
    CHEMIN passe au filtre (REPONSE_FICHIER). Invariants : le heredoc reste
    le seul stdin (deux occurrences de PYSONDE : l'ouverture et le
    terminateur), le jeton ne transite que par l'en-tête PRIVATE-TOKEN, et
    la transmission par variable d'environnement a disparu."""
    assert 'fichier="$(mktemp)"' in run_sonde, "mktemp attendu"
    assert 'trap \'rm -f "$fichier"\' EXIT' in run_sonde, "trap de nettoyage attendu"
    assert 'printf \'%s\' "$reponse" > "$fichier"' in run_sonde, (
        "le builtin printf écrit la réponse (pas de limite exec)"
    )
    assert 'REPONSE_FICHIER="$fichier"' in run_sonde, (
        "seul le CHEMIN passe au filtre"
    )
    assert 'REPONSE="$reponse"' not in run_sonde, (
        "l'ancienne transmission par variable d'environnement a disparu"
    )
    assert run_sonde.count("PYSONDE") == 2, (
        "le heredoc PYSONDE reste le seul contenu du stdin du filtre (ouverture + terminateur)"
    )
    assert "-H \"PRIVATE-TOKEN: $GITLAB_TOKEN\"" in run_sonde, (
        "le jeton ne transite QUE par l'en-tête PRIVATE-TOKEN"
    )
    assert 'os.environ.get("REPONSE_FICHIER"' in run_sonde, (
        "le filtre lit le fichier (jamais un corps en variable d'environnement)"
    )


def test_env_drift_declare_reponse_fichier() -> None:
    """La garde de dérive suit : REPONSE_FICHIER remplace REPONSE dans
    _TECHNICAL_VARS (description du même style — variable technique de
    l'étape, jamais un réglage opérateur)."""
    texte = _lire(ENV_DRIFT)
    m = re.search(r'"REPONSE_FICHIER":\s*"([^"]+)"', texte)
    assert m, "_TECHNICAL_VARS : entrée REPONSE_FICHIER attendue"
    assert m.group(1).strip(), "la description doit être non vide (garde lot 37)"
    assert "lot 108" in m.group(1), "la description cite le lot"
    assert not re.search(r'^\s*"REPONSE":', texte, re.MULTILINE), (
        "l'ancienne entrée REPONSE est remplacée (pas doublée)"
    )


# ------------------------------- pipeline.yml : la sonde (exécution réelle)


def _executer_etape(tmp_path: Path, run: str, corps: str, allowed: str):
    """Exécute POUR DE VRAI le script de l'étape sonde (moule lot 103) :
    faux curl en tête de PATH (journal des arguments + corps servi depuis un
    fichier, AUCUN réseau), bash -e via le helper _execute du lot 101,
    GITHUB_OUTPUT temporaire, TMPDIR isolé pour prouver que mktemp+trap ne
    laissent RIEN. Rend (ligne todo=, arguments vus par curl, résidus)."""
    fakebin = tmp_path / "bin"
    fakebin.mkdir(exist_ok=True)
    curl = fakebin / "curl"
    curl.write_text(FAUX_CURL, encoding="utf-8")
    curl.chmod(0o755)
    if not isinstance(corps, str):
        corps = json.dumps(corps)
    corps_fichier = tmp_path / "corps.txt"
    corps_fichier.write_text(corps, encoding="utf-8")
    journal = tmp_path / "curl_journal.log"
    sortie = tmp_path / "github_output.txt"
    sortie.touch()
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env = {
        "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmpdir),
        "GITLAB_TOKEN": JETON,
        "GITLAB_URL": "https://gitlab.example",
        "GITLAB_NAMESPACE": "groupe",
        "GITLAB_TASKS_PROJECT": "taches",
        "ALLOWED_AUTHORS": allowed,
        "GITHUB_OUTPUT": str(sortie),
        "FAUX_CURL_JOURNAL": str(journal),
        "FAUX_CURL_CORPS": str(corps_fichier),
    }
    proc = _execute(run, tmp_path, env)
    assert proc.returncode == 0, proc.stderr
    todo = ""
    for ligne in sortie.read_text(encoding="utf-8").splitlines():
        if ligne.startswith("todo="):
            todo = ligne.removeprefix("todo=")
    args = journal.read_text(encoding="utf-8").splitlines() if journal.exists() else []
    residus = [p.name for p in tmpdir.iterdir()]
    return todo, args, residus


CAS_GROS_CORPS = [
    # (~150 Ko, auteur autorisé → true) : LE cas que le plafond exec tuait.
    ("gros-corps-150k-autorise", None, "bob", "true"),
    # (~300 Ko, auteur étranger → false) : le gros corps ne bypass pas le filtre.
    ("gros-corps-300k-etranger", None, "bob", "false"),
    # (~300 Ko, corps illisible → false, étape vivante) : erreur d'API → run sauté.
    ("gros-corps-300k-illisible", None, "bob", "false"),
]


@pytest.mark.parametrize(
    "nom,corps_impose,allowed,attendu",
    CAS_GROS_CORPS,
    ids=[c[0] for c in CAS_GROS_CORPS],
)
def test_sonde_gros_corps_par_cas(run_sonde, tmp_path, nom, corps_impose, allowed, attendu):
    """Exécution réelle avec des corps supérieurs au plafond exec
    (131 072 octets) : ~150 Ko avec auteur autorisé → true (LE cas que le
    défaut tuait), ~300 Ko avec auteur étranger → false (le filtre reste
    l'autorité), ~300 Ko illisible → false avec une étape VIVANTE (erreur
    d'API → run sauté). Aucun fichier temporaire ne subsiste (trap EXIT)."""
    if nom == "gros-corps-150k-autorise":
        corps = _corps_gros(150 * 1024, "bob", 50)
    elif nom == "gros-corps-300k-etranger":
        corps = _corps_gros(300 * 1024, "eve", 100)
    else:
        corps = "<html>504 Gateway Time-out</html>" + "x" * (300 * 1024)
    assert len(corps.encode("utf-8")) > 131_072, "le cas doit dépasser le plafond exec"
    todo, _args, residus = _executer_etape(tmp_path, run_sonde, corps, allowed)
    assert todo == attendu, f"{nom} : todo={todo!r}, attendu {attendu!r}"
    assert residus == [], f"{nom} : aucun fichier temporaire ne doit subsister (trap EXIT)"


def test_sonde_gros_corps_jeton_en_tete_seulement(run_sonde, tmp_path):
    """Sur un GROS corps (~150 Ko), le jeton ne transite toujours QUE par
    l'en-tête PRIVATE-TOKEN — vérifié contre le JOURNAL du faux curl, pas
    contre le texte de l'étape."""
    todo, args, _residus = _executer_etape(
        tmp_path, run_sonde, _corps_gros(150 * 1024, "bob", 50), "bob"
    )
    assert todo == "true", "le gros corps autorisé doit répondre true"
    assert args, "le faux curl doit avoir été appelé (journal non vide)"
    urls = [a for a in args if "/api/v4/projects/" in a]
    assert urls, "l'URL de l'API issues doit être passée à curl"
    assert all(JETON not in u for u in urls), "le jeton ne doit JAMAIS être dans l'URL"
    en_tetes = [a for a in args if a.startswith("PRIVATE-TOKEN:")]
    assert en_tetes == [f"PRIVATE-TOKEN: {JETON}"], (
        "le jeton ne transite QUE par l'en-tête PRIVATE-TOKEN"
    )
    hors_en_tete = [a for a in args if not a.startswith("PRIVATE-TOKEN:")]
    assert all(JETON not in a for a in hors_en_tete), (
        "aucun argument hors en-tête ne porte le jeton"
    )


def test_sept_cas_lot103_restent_verts(run_sonde, tmp_path):
    """Non-régression directe des sept cas du contrat lot 103, exécutés sur
    le NOUVEAU mécanisme (fichier temporaire) : autorisé → true, étranger →
    false, filtre absent → true, liste vide / 401 / illisible / vide →
    false — et aucun fichier temporaire résiduel."""
    cas = [
        ("auteur-autorise", [{"author": {"username": "bob"}}], "bob", "true"),
        ("auteur-non-autorise", [{"author": {"username": "eve"}}], "bob", "false"),
        ("allowed-authors-vide", [{"author": {"username": "bob"}}], "", "true"),
        ("liste-vide", [], "bob", "false"),
        ("message-401", {"message": "401 Unauthorized"}, "bob", "false"),
        ("corps-illisible", "<html>504 Gateway Time-out</html>", "bob", "false"),
        ("corps-vide", "", "bob", "false"),
    ]
    for nom, corps, allowed, attendu in cas:
        sous = tmp_path / nom
        sous.mkdir()
        todo, _args, residus = _executer_etape(sous, run_sonde, corps, allowed)
        assert todo == attendu, f"{nom} : todo={todo!r}, attendu {attendu!r}"
        assert residus == [], f"{nom} : résidus {residus}"


# ------------------------------------------------------------------- Docs


def test_docs_lots_readme_lot108() -> None:
    """La chaîne documentaire suit (pattern de chaque lot) : ligne 108 de
    LOTS.md, section README placée avant « Différences », avec la limite
    honnête du cache (l'efficacité réelle ne se prouve pas hors GitHub — la
    preuve opérateur est la présence de couches « CACHED » au deuxième run)."""
    lots = _lire(LOTS)
    assert re.search(r"^\| 108 \|", lots, re.MULTILINE), "LOTS.md : ligne 108 attendue"
    readme = _lire(README)
    idx_section = readme.find("lot 108")
    idx_diff = readme.find("## Différences par rapport à la version n8n d'origine")
    assert idx_section != -1, "README : section lot 108 attendue"
    assert idx_diff != -1 and idx_section < idx_diff, (
        "la section lot 108 précède « Différences » (ordre des lots)"
    )
    assert "CACHED" in readme, "README : la preuve opérateur (couches CACHED) est nommée"
