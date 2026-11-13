"""Lot 109 — passe d'audit : le filtre d'auteurs de la sonde applique la
sémantique EXACTE du pipeline (issue_trust).

DÉFAUT prouvé par scripts/repro_lot109_sonde_filtre_auteurs.py (5/5 AVANT
sur l'état lot 108) : l'étape « Sonde GitLab » (id: sonde) de
.github/workflows/pipeline.yml appliquait ALLOWED_AUTHORS avec SA propre
sémantique — comparaison EXACTE de la chaîne `(i.get("author") or
{}).get("username") in auteurs` — plus restrictive que l'autorité aval que
le lot 90 promettait (« filtre auteurs appliqué comme en aval ») :

  - issue_trust.parse_allowlist + is_allowed_user (le code que le pipeline
    applique vraiment — pipeline.py filter_allowed_tasks, sur la liste
    produite par config._parse_csv) : entrées en MINUSCULES (les noms
    d'utilisateur GitLab ne sont pas sensibles à la casse), préfixe @
    toléré, entrées id:<n> appariées sur l'ID numérique de l'auteur ;
  - la sonde : aucune de ces trois tolérances.

Trois sous-cas rendaient la sonde strictement plus restrictive : un opérateur
qui écrit « Bob » là où GitLab renvoie « bob » (ou l'inverse), qui note
« @alice » (forme que parse_allowlist retire), ou qui utilise la forme
« id:7 » documentée au lot 17 (l'ID numérique survit au renommage du compte)
obtenait todo=false À CHAQUE heure : le run horaire est sauté en PERMANENCE
(job vert, ~1 min facturée, Telegram silencieux par design sur run sauté) et
la propriété de poller « l'heure suivante rattrape » est fausse — une
divergence permanente ne se rattrape jamais. Famille exacte du défaut lot
103 (la sonde ne lançait jamais le pipeline), passée inaperçue pour la même
raison : les tests lot 90/103 n'ont jamais exercé que la forme
minuscule-sans-@-sans-id, et le test lot 90 figeait la LIGNE du filtre sans
jamais vérifier sa sémantique.

CORRECTIF : le filtre heredoc de la sonde devient un miroir fidèle de
issue_trust (même ordre des opérations : strip + minuscules d'abord, puis
détection id:, puis lstrip du @ ; appariement is_allowed_user : ID entier
d'abord, nom en minuscules ensuite). Ce fichier verrouille la PARITÉ en
exécutant POUR DE VRAI l'étape (moule lot 103 : faux curl en tête de PATH,
bash -e, GITHUB_OUTPUT temporaire) ET l'autorité issue_trust réelle (le
module du dépôt) sur les MÊMES cas — toute divergence future casse ce
fichier, pas des heures de production.

Invariants conservés : le jeton ne transite QUE par l'en-tête PRIVATE-TOKEN
(vérifié contre le JOURNAL du faux curl), heredoc seul sur le stdin du
filtre, « erreur d'API → run sauté », ALLOWED_AUTHORS vide → pas de filtre
(le sept cas lot 103 reste vert), le passage par environnement
ALLOWED_AUTHORS="$ALLOWED_AUTHORS" inchangé.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from test_lot101_workflow_pipeline_env import _execute, _lire_workflow

from opencode_pipeline.config import _parse_csv
from opencode_pipeline.issue_trust import is_allowed_user, parse_allowlist

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "pipeline.yml"

# Valeur de test : le jeton est FRAIS (jamais un vrai), il n'atteint que le
# journal du faux curl.
JETON = "glpat-sonde-jeton-de-preuve"

FAUX_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAUX_CURL_JOURNAL"
cat "$FAUX_CURL_CORPS"
"""

# Les cas de PARITÉ : (nom, corps GitLab, ALLOWED_AUTHORS, todo attendu).
# L'attendu est TOUJOURS le verdict de l'autorité aval (issue_trust) sur les
# mêmes données — recalculé dans test_parite_autorite_aval — la valeur
# littérale ci-dessous ne fait que documenter le cas.
CAS_PARITE = [
    ("forme-lot103", [{"author": {"username": "bob", "id": 1}}], "bob", "true"),
    ("casse-variable-majuscule", [{"author": {"username": "bob", "id": 1}}], "Bob", "true"),
    ("casse-auteur-majuscule", [{"author": {"username": "Bob", "id": 1}}], "bob", "true"),
    ("arobase", [{"author": {"username": "alice", "id": 2}}], "@alice", "true"),
    ("id-numerique", [{"author": {"username": "renomme", "id": 7}}], "id:7", "true"),
    ("id-majuscule", [{"author": {"username": "x", "id": 9}}], "ID:9", "true"),
    ("mixte", [{"author": {"username": "bob", "id": 1}}, {"author": {"username": "eve", "id": 3}}], "Bob, @carole, id:7, id:1", "true"),
    # Lot 116 — régression attrapée à la fusion : un correctif tiers
    # re-indentait la définition d'autorise ET le filtre DANS la boucle for
    # (filtrage cumulatif sur ensembles PARTIELS) : une issue appariée par une
    # entrée ULTÉRIEURE était écartée pour toujours par une entrée antérieure.
    # Les cas ci-dessus ne voyaient rien (l'auteur qui matche la PREMIÈRE
    # entrée survit au filtrage partiel) ; ceux-ci échouent tant que le
    # filtre n'est pas revenu HORS de la boucle (ensembles complets d'abord).
    ("id-non-premiere-entree", [{"author": {"username": "eve", "id": 7}}], "alice, id:7", "true"),
    ("nom-non-premiere-entree", [{"author": {"username": "zoe", "id": 9}}], "id:3, adam, Zoe", "true"),
    ("etranger-reste-dehors", [{"author": {"username": "eve", "id": 3}}], "BOB", "false"),
    ("sans-auteur", [{"author": None}], "bob", "false"),
    ("vide-contrat-lot103", [{"author": {"username": "bob", "id": 1}}], "", "true"),
]


@pytest.fixture(scope="module")
def run_sonde() -> str:
    """Le `run` de l'étape id: sonde, extrait du vrai workflow (lecteur lot
    102 — échec bruyant hors sous-ensemble)."""
    workflow = _lire_workflow(WORKFLOW)
    sonde = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("id") == "sonde"]
    assert sonde, "étape id: sonde introuvable dans .github/workflows/pipeline.yml"
    return sonde[0]["run"]


def _executer(tmp_path: Path, run: str, corps: list | str, allowed: str) -> tuple[str, list[str]]:
    """Exécute POUR DE VRAI l'étape sonde : faux curl en tête de PATH
    (journal des arguments + corps servi depuis un fichier), bash -e via le
    helper lot 101 (garde lot 104 sur bash absent), GITHUB_OUTPUT
    temporaire. Rend (ligne todo=, arguments vus par curl)."""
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
    env = {
        "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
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
    return todo, args


def _verdict_aval(allowed: str, issues: list) -> str:
    """Le verdict AVAL : la chaîne EXACTE du pipeline — config._parse_csv
    (la variable brute devient la liste de l'allowlist) puis, si la liste
    est VIDE, PAS de filtre (pipeline.py filter_allowed_tasks : liste vide =
    tasks rendues telles quelles — le contrat lot 103), sinon issue_trust
    parse_allowlist + is_allowed_user : une issue gardée si SON auteur est
    autorisé ; au moins une gardée → le pipeline a du travail → la sonde
    doit répondre true."""
    entrees = _parse_csv(allowed)
    if not entrees:
        return "true"  # liste vide = pas de filtre (filter_allowed_tasks)
    noms, ids = parse_allowlist(entrees)

    def issue_gardee(issue: dict) -> bool:
        auteur = issue.get("author") or {}
        return is_allowed_user(auteur, noms, ids)

    return "true" if any(issue_gardee(i) for i in issues) else "false"


@pytest.mark.parametrize(
    "nom,corps,allowed,attendu",
    CAS_PARITE,
    ids=[c[0] for c in CAS_PARITE],
)
def test_parite_etapes_reelles(run_sonde, tmp_path, nom, corps, allowed, attendu):
    """Exécution réelle : la sonde répond EXACTEMENT comme l'autorité aval
    sur les mêmes données — les trois sous-cas que l'ancien filtre ratait
    (casse, @, id:) répondent true, l'étranger reste dehors, le contrat
    lot 103 (ALLOWED_AUTHORS vide → pas de filtre) reste entier."""
    todo, _ = _executer(tmp_path, run_sonde, corps, allowed)
    issues = corps if isinstance(corps, list) else []
    assert todo == attendu, f"{nom} : sonde={todo!r}, attendu {attendu!r}"
    assert todo == _verdict_aval(allowed, issues), (
        f"{nom} : la sonde ({todo!r}) diverge de l'autorité aval "
        f"({_verdict_aval(allowed, issues)!r}) — divergence permanente "
        "interdite (le poller ne rattrape pas)"
    )


def test_garde_texte_filtre_miroir(run_sonde):
    """Le filtre de la sonde est le miroir d'issue_trust (markers présents)
    et l'ANCIENNE ligne exacte est interdite : toute régression texte
    casse CE test avant de casser des heures de production."""
    assert 'entrees = [e.strip().lower() for e in os.environ.get("ALLOWED_AUTHORS", "")' in run_sonde
    assert 'entree[len("id:"):]' in run_sonde
    assert 'entree.startswith("id:")' in run_sonde
    assert 'lstrip("@")' in run_sonde
    assert 'str(auteur.get("username") or "").lower() in noms' in run_sonde
    assert "isinstance(ident, int) and not isinstance(ident, bool)" in run_sonde
    assert '(i.get("author") or {}).get("username") in auteurs' not in run_sonde


def test_commentaire_parite_nomme_l_autorite(run_sonde):
    """Le commentaire du filtre nomme l'autorité (issue_trust) et la raison
    (une sonde plus restrictive saute des heures pour toujours) — le Pourquoi
    reste lisible dans le workflow, pas seulement dans les tests."""
    assert "issue_trust" in run_sonde
    assert "Lot 109" in run_sonde
    assert "PLUS RESTRICTIVE" in run_sonde


def test_passage_environnement_inchange(run_sonde):
    """La variable atteint le filtre par l'environnement de l'étape
    (inchangé lot 90) — seul le CONTENU du filtre a changé."""
    assert 'ALLOWED_AUTHORS="$ALLOWED_AUTHORS"' in run_sonde


def test_jeton_en_tete_seule_sur_cas_parite(run_sonde, tmp_path):
    """Sur un cas de parité exécuté en réel, le jeton ne transite QUE par
    l'en-tête PRIVATE-TOKEN : jamais dans l'URL ni dans un argument
    (vérifié contre le JOURNAL du faux curl, pas contre le texte)."""
    _, args = _executer(
        tmp_path, run_sonde,
        [{"author": {"username": "bob", "id": 1}}], "Bob",
    )
    assert args, "le faux curl doit avoir journalisé ses arguments"
    for ligne in args:
        assert JETON not in ligne.replace("PRIVATE-TOKEN: " + JETON, ""), (
            f"jeton hors en-tête : {ligne!r}"
        )
    assert any("PRIVATE-TOKEN: " + JETON in ligne for ligne in args), (
        "l'en-tête PRIVATE-TOKEN doit rester la seule voie du jeton"
    )


def test_contrat_lot103_conserve():
    """Les sept cas du contrat lot 103 restent en place (le correctif ne
    change pas la façon dont curl rend le corps ni le fail-closed API) :
    le fichier et ses cas d'exécution réelle sont intacts."""
    source = (REPO / "tests" / "test_lot103_sonde_gitlab_stdin.py").read_text(encoding="utf-8")
    assert source.count('    ("') >= 7, "les cas du contrat lot 103 ont disparu"
    for marqueur in (
        '"auteur-autorise"',
        '"auteur-non-autorise"',
        '"allowed-authors-vide"',
        '"liste-vide"',
        '"message-401"',
        '"corps-illisible"',
        '"corps-vide"',
    ):
        assert marqueur in source, f"cas lot 103 manquant : {marqueur}"


def test_test_lot90_adapte_a_la_parite():
    """Le test lot 90 qui figeait l'ANCIENNE ligne du filtre verrouille
    désormais le miroir (adaptation assumée, tracée à LOTS.md ligne 109) :
    il exige les markers du miroir et interdit l'ancienne ligne. (Le scan
    porte sur la FIN de l'assertion d'interdiction — le littéral complet
    existe par construction dans le texte du test qui l'interdit.)"""
    source = (REPO / "tests" / "test_lot90_sonde_horaire.py").read_text(encoding="utf-8")
    assert 'entree[len("id:"):]' in source
    assert 'lstrip("@")' in source
    assert "in auteurs' not in bloc" in source


def test_chaine_doc_lot109():
    """La chaîne documentaire du lot est complète : README (§ lot 109),
    LOTS.md (ligne 109), GUIDE_EXPLOITATION (mention), AGENTS.md (cartes
    .github/workflows/ à jour des lots 108 ET 109 — l'écart
    CARTE-108-ABSENTE prouvé par le repro est refermé ici)."""
    readme = (REPO / "GUIDE_COMPLET.md").read_text(encoding="utf-8")
    assert "lot 109" in readme, "README : section lot 109 absente"
    lots = (REPO / "LOTS.md").read_text(encoding="utf-8")
    assert "\n| 109 " in lots, "LOTS.md : ligne 109 absente"
    guide = (REPO / "GUIDE_EXPLOITATION.md").read_text(encoding="utf-8")
    assert "lot 109" in guide, "GUIDE_EXPLOITATION : mention lot 109 absente"
    agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "lot 108" in agents, "AGENTS.md : carte sans mention du lot 108 (CARTE-108-ABSENTE)"
    assert "lot 109" in agents, "AGENTS.md : carte sans mention du lot 109"
