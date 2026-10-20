"""Lot 103 — la sonde GitLab lit la réponse de l'API POUR DE VRAI (le cron
horaire redevient fonctionnel), et deux gardes ne dépendent plus d'un chmod
inopérant pour root.

DÉFAUT 1 (bloquant, opérateur — exécution de l'étape avec un faux curl
renvoyant [{"author":{"username":"bob"}}] → todo=false) : l'étape « Sonde
GitLab » (id: sonde) de .github/workflows/pipeline.yml alimentait son filtre
python par LE TUBE ET LE HEREDOC À LA FOIS —

    todo=$(printf '%s' "$reponse" | ALLOWED_AUTHORS="$ALLOWED_AUTHORS" python3 - << 'PYSONDE'

Les deux visent l'entrée standard de python3 et le HEREDOC GAGNE (il porte
le script) : json.load(sys.stdin) relisait une entrée déjà consommée (EOF
immédiat) → « réponse GitLab illisible » → print("false") → todo=false
TOUJOURS → le cron horaire ne lançait JAMAIS le pipeline (~1 min facturée
par heure, zéro issue traitée — exactement le scénario que la sonde devait
éviter). Le test du lot 90 ne vérifiait que le TEXTE de l'étape (chaînes
présentes dans le run) — d'où le défaut passé inaperçu à chaque validation.
Ici l'étape est exécutée POUR DE VRAI : un faux curl en tête de PATH écrit
ses arguments dans un journal et imprime le corps fourni (AUCUN réseau),
bash -e exécute le script extrait du YAML avec le lecteur lot 102
(`_lire_workflow`), et la ligne `todo=` écrite dans GITHUB_OUTPUT est
comparée à l'attendu pour les sept cas du contrat.

Lot 104 : l'exécution passe par le helper _execute du lot 101,
qui échoue BRUYAMMENT si bash manque (pytest.fail nommant le remède « apk
add bash dans Dockerfile.test » — l'image de test Alpine ne l'embarquait
pas ; GitHub exécute les étapes avec bash, un autre shell ne serait pas
fidèle). Garde complète : tests/test_lot104_image_test_bash.py.

Correctif (deux lignes, rien d'autre) : la réponse passe par
l'ENVIRONNEMENT du filtre — `todo=$(REPONSE="$reponse"
ALLOWED_AUTHORS="$ALLOWED_AUTHORS" python3 - << 'PYSONDE'` — et le filtre
lit `json.loads(os.environ.get("REPONSE", ""))`. Le jeton reste en en-tête
PRIVATE-TOKEN, jamais dans l'URL ni dans un argument (testé contre le
journal du faux curl).

DÉFAUT 2 (CI GitHub rouge) : deux tests dépendaient d'un chmod 0o555 que
ROOT contourne (le job `test` de .github/workflows/ci.yml tourne dans le
conteneur python:3.12-slim, en root — les refus d'écriture attendus n'ont
pas lieu et la CI échouait ; `make test` n'est pas concerné : l'image de
test tourne en node). Garde appliquée aux deux tests —
`@pytest.mark.skipif(os.geteuid() == 0, ...)` — même mécanique que
tests/test_hardening.py : le test reste intégral en utilisateur normal et
devient sans objet en root au lieu de mentir.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from test_lot101_workflow_pipeline_env import _execute, _lire_workflow

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "pipeline.yml"

# Valeurs de test : le jeton est FRAIS à chaque cas (jamais un vrai), le
# namespace/projet n'atteignent que le journal du faux curl.
JETON = "glpat-sonde-jeton-de-preuve"

FAUX_CURL = """#!/bin/sh
printf '%s\\n' "$@" >> "$FAUX_CURL_JOURNAL"
cat "$FAUX_CURL_CORPS"
"""

# Les sept cas du contrat de la sonde : (nom, corps renvoyé par « GitLab »,
# ALLOWED_AUTHORS, ligne todo= attendue). Les deux cas « true attendu » sont
# ceux que le défaut faisait répondre false — TOUJOURS.
CAS = [
    ("auteur-autorise", [{"author": {"username": "bob"}}], "bob", "true"),
    ("auteur-non-autorise", [{"author": {"username": "eve"}}], "bob", "false"),
    ("allowed-authors-vide", [{"author": {"username": "bob"}}], "", "true"),
    ("liste-vide", [], "bob", "false"),
    ("message-401", {"message": "401 Unauthorized"}, "bob", "false"),
    ("corps-illisible", "<html>504 Gateway Time-out</html>", "bob", "false"),
    ("corps-vide", "", "bob", "false"),
]


@pytest.fixture
def run_sonde() -> str:
    """Le `run` de l'étape id: sonde, extrait du vrai workflow (lecteur lot
    102 — aucune dépendance YAML, échec bruyant hors sous-ensemble)."""
    workflow = _lire_workflow(WORKFLOW)
    sonde = [s for s in workflow["jobs"]["pipeline"]["steps"] if s.get("id") == "sonde"]
    assert sonde, "étape id: sonde introuvable dans .github/workflows/pipeline.yml"
    return sonde[0]["run"]


def _executer_etape(tmp_path: Path, run: str, corps: str, allowed: str) -> tuple[str, list[str]]:
    """Exécute POUR DE VRAI le script de l'étape sonde : faux curl en tête de
    PATH (journal des arguments + corps servi depuis un fichier), bash -e via
    le helper _execute du lot 101 (garde lot 104 sur bash absent),
    GITHUB_OUTPUT temporaire. Rend (ligne todo=, arguments vus par curl)."""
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
        # Le faux curl GAGNE (tête de PATH) ; le reste (python3, sed) vient
        # du PATH réel de l'environnement de test.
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


def test_etape_sonde_presente_par_id(run_sonde):
    """La garde s'accroche à `id: sonde` (ce que les étapes conditionnées
    référencent) — pas au nom affiché : une restructuration du workflow qui
    renomme l'étape ou perd son id doit casser CE test, pas la sonde."""
    assert 'echo "todo=$todo" >> "$GITHUB_OUTPUT"' in run_sonde
    assert "PYSONDE" in run_sonde


@pytest.mark.parametrize(
    "nom,corps,allowed,attendu",
    CAS,
    ids=[c[0] for c in CAS],
)
def test_sonde_todo_par_cas(run_sonde, tmp_path, nom, corps, allowed, attendu):
    """Exécution réelle : la ligne `todo=` de GITHUB_OUTPUT reflète le
    contrat — auteur autorisé → true (LE cas que le défaut tuait), auteur
    étranger → false, filtre absent → true (pas de filtre, le pipeline
    reste l'autorité), liste vide / 401 / corps illisible / corps vide →
    false (run sauté, l'heure suivante retentera)."""
    todo, _args = _executer_etape(tmp_path, run_sonde, corps, allowed)
    assert todo == attendu, f"{nom} : todo={todo!r}, attendu {attendu!r}"


def test_jeton_ne_transite_que_par_en_tete_private_token(run_sonde, tmp_path):
    """Le jeton GitLab n'apparaît JAMAIS dans l'URL passée à curl (ni dans
    un autre argument) : il transite uniquement par l'en-tête
    PRIVATE-TOKEN — vérifié contre le JOURNAL des arguments du faux curl,
    pas contre le texte de l'étape."""
    _todo, args = _executer_etape(
        tmp_path, run_sonde, '[{"author": {"username": "bob"}}]', "bob"
    )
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
