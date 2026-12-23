"""Lot 106 — le job Actions smoke construit avec le cache GHA et nomme ses échecs.

Constat (chantier ouvert depuis les lots 90-99, constat « job Actions smoke ») :
le runner GitHub Actions ne garde AUCUN cache de couches Docker — le job
`smoke` de .github/workflows/ci.yml reconstruisait l'image ~2,5 Go à CHAQUE
push/PR (~10-15 min), en rejaouant TOUS les téléchargements froids (apk, npm
ci des 81 archives, pip, ECC, gitleaks) : un accident réseau d'une seconde
rendait le job rouge (la classe exacte que le lot 92 a fermée côté local pour
gitleaks — « wget: bad address »), et le re-run repartait de zéro. Et quand le
job tombait, il ne disait RIEN de sa cause (espace disque ? builder ? réseau ?)
— le classique « no space left on device » ne se lisait nulle part.

Deux mécanismes, aucun masquage (l'image construite et le smoke test restent
l'autorité, le job reste rouge en cas d'échec) :
  1. CACHE — le Makefile paramétrise la COMMANDE de build (`BUILD_COMMAND`,
     défaut INCHANGÉ : `DOCKER_BUILDKIT=1 docker build --progress=plain`) et
     le job smoke y branche un builder buildx en driver docker-container
     (`opencode-ci` — le driver docker ne sait NI lire NI exporter le cache
     type=gha) avec `--cache-from type=gha` /
     `--cache-to type=gha,mode=max,ignore-error=true` puis `--load` (l'image
     construite DANS le builder conteneur doit rejoindre le démon pour le
     docker run durci). BUILD_ARGS et -t restent ajoutés par la recette
     `build:` elle-même : l'appelant CI ne réécrit que la commande, pas le
     mécanisme — `make build` local ne change pas ;
  2. DIAGNOSTIC — une étape finale `if: always()` affiche `df -h /`,
     `docker system df` et `docker buildx ls` même en échec, chaque ligne
     tolérante (`|| true`) pour ne jamais rendre rouge un run vert.

Pattern lot 88 : les contrôles se font par MOTIFS DE TEXTE précis (aucune
dépendance YAML — le projet n'en a aucune, règle lot 102). Le `make -n`
suit le motif lot 85 (skip si make absent — le job CI test tourne dans
python:3.12-slim sans make ; l'image de test et l'atelier l'ont).
"""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CI = REPO / ".github" / "workflows" / "ci.yml"
MAKEFILE = REPO / "Makefile"
GUIDE = REPO / "GUIDE_EXPLOITATION.md"
README = REPO / "GUIDE_COMPLET.md"
LOTS = REPO / "LOTS.md"
AGENTS = REPO / "AGENTS.md"

# La commande EXACTE branchée par le job smoke (le geste CI complet, dans
# l'ordre : builder nommé, --load, fidélité de log, cache lecture puis
# écriture tolérante).
BUILD_COMMAND_CI = (
    'make smoke BUILD_COMMAND="docker buildx build --builder opencode-ci '
    '--load --progress=plain --cache-from type=gha '
    '--cache-to type=gha,mode=max,ignore-error=true"'
)


def _lire(chemin: Path) -> str:
    return chemin.read_text(encoding="utf-8")


# ------------------------------------------------------------- Makefile


def test_build_command_defaut_inchange() -> None:
    """Le défaut de BUILD_COMMAND est le build classique — make build local
    (et compose, Dockerfile.test, l'image de test) se comporte exactement
    comme avant le lot : c'est la condition du mécanisme (un paramètre dont
    le défaut dérive est un piège, pas une paramétrisation)."""
    texte = _lire(MAKEFILE)
    assert re.search(
        r"^BUILD_COMMAND \?= DOCKER_BUILDKIT=1 docker build --progress=plain$",
        texte,
        re.MULTILINE,
    ), "BUILD_COMMAND doit avoir le défaut historique (build classique)"
    assert re.search(
        r"^\t\$\(BUILD_COMMAND\) \$\(BUILD_ARGS\) -t \$\(IMAGE\) \.$",
        texte,
        re.MULTILINE,
    ), "la recette build: doit déléguer à $(BUILD_COMMAND) et ajouter BUILD_ARGS/-t"


def test_aucun_cache_gha_dans_le_makefile() -> None:
    """Le cache type=gha n'existe QUE dans le job CI — aucune recette ni
    variable du Makefile ne doit en dépendre (le build local ne parle pas au
    service de cache de GitHub ; les mentions du commentaire documentent le
    geste CI, elles ne l'exécutent pas)."""
    for ligne in _lire(MAKEFILE).splitlines():
        if "type=gha" in ligne:
            assert ligne.lstrip().startswith("#"), (
                f"ligne de recette/variable avec type=gha interdite : {ligne!r}"
            )


def test_smoke_restela_recette_durcie() -> None:
    """Le run durci reste la recette du Makefile (autorité unique) : smoke
    dépend de build et lance smoke_test.py dans le conteneur durci — le job
    CI ne réécrit que la COMMANDE de build, jamais le run."""
    texte = _lire(MAKEFILE)
    assert re.search(r"^smoke: build$", texte, re.MULTILINE), "smoke: dépend de build"
    assert (
        "\tdocker run --rm $(HARDEN) $(IMAGE) python3 smoke_test.py" in texte
    ), "le run durci (HARDEN) reste la recette smoke du Makefile"


def test_make_n_smoke_la_commande_ci_traverse_le_prerequis() -> None:
    """Preuve mécanique (sans docker) : la BUILD_COMMAND du job CI passe par
    le prérequis build: (BUILD_ARGS et -t ajoutés par la recette) ET le run
    durci reste en seconde position — make -n n'exécute rien."""
    if shutil.which("make") is None:
        pytest.skip("make absent de l'environnement (présent dans l'image de test)")
    proc = subprocess.run(
        ["make", "-n", "--dry-run", "smoke", "BUILD_COMMAND=echo BUILD-X"],
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert (
        "echo BUILD-X --build-arg ECC_SHIELD_BUILD=strict "
        "--build-arg PERMISSIONS_PROBE=strict -t opencode-pipeline ." in proc.stdout
    ), "la BUILD_COMMAND doit traverser smoke→build avec BUILD_ARGS et -t ajoutés par la recette"
    assert "docker run --rm --read-only" in proc.stdout, (
        "le run durci reste la seconde moitié de make smoke"
    )


# ----------------------------------------------------------------- ci.yml


def test_ci_smoke_build_via_buildx_cache_gha() -> None:
    """Le job smoke construit via BUILD_COMMAND : builder nommé, --load
    (l'image doit rejoindre le démon pour le run durci), --progress=plain
    (fidélité de log inchangée), cache GHA en lecture ET écriture tolérante."""
    texte_ci = _lire(CI)
    assert BUILD_COMMAND_CI in texte_ci, (
        "le job smoke doit brancher le builder buildx + cache GHA via BUILD_COMMAND"
    )


def test_ci_smoke_builder_container_driver_avant_le_build() -> None:
    """Le builder « opencode-ci » (driver docker-container — le driver docker
    ne sait ni lire ni exporter type=gha) est créé AVANT l'étape de build, avec
    le repli inspect qui nomme l'état si le builder existe déjà."""
    texte_ci = _lire(CI)
    idx_builder = texte_ci.find("docker buildx create --name opencode-ci --driver docker-container")
    idx_build = texte_ci.find(BUILD_COMMAND_CI)
    assert idx_builder != -1, "étape de création du builder docker-container attendue"
    assert idx_build != -1, "étape de build via BUILD_COMMAND attendue"
    assert idx_builder < idx_build, "le builder doit être prêt AVANT le build"
    assert "docker buildx inspect --builder opencode-ci" in texte_ci, (
        "le repli inspect doit nommer l'état d'un builder déjà présent"
    )


def test_ci_smoke_diagnostic_final_toujours_et_inoffensif() -> None:
    """L'étape de diagnostic est conditionnée always() (elle parle AUSSI en
    échec), vient APRÈS le build, affiche disque + poids docker + builder, et
    chaque commande est tolérante (|| true) : un diagnostic ne doit jamais
    rendre rouge un run vert — et ne masque rien (le job reste rouge)."""
    texte_ci = _lire(CI)
    m_diag = re.search(
        r"- name: Diagnostic final \(toujours — nomme la cause d'un échec\)\n"
        r"(?:        #[^\n]*\n)*"
        r"        if: always\(\)\n"
        r"        run: \|\n((?:          [^\n]*\n?)+)",
        texte_ci,
    )
    assert m_diag, "étape de diagnostic if: always() attendue après le build"
    corps = m_diag.group(1)
    idx_diag = m_diag.start()
    assert idx_diag > texte_ci.find(BUILD_COMMAND_CI), "le diagnostic suit le build"
    for commande in ("df -h / || true", "docker system df || true", "docker buildx ls || true"):
        assert commande in corps, f"diagnostic : « {commande} » attendu (tolérant)"
    assert "no space left on device" in corps, (
        "le diagnostic doit nommer l'erreur classique de saturation disque"
    )


def test_ci_smoke_timeout_job_test_et_declencheurs_inchanges() -> None:
    """Non-régression : timeout-minutes 60, déclencheurs push/PR, job test
    (pytest + --require-hashes + même digest que .gitlab-ci.yml) — le lot ne
    touche QUE le job smoke."""
    texte_ci = _lire(CI)
    assert "timeout-minutes: ${{ fromJSON(vars.CI_SMOKE_TIMEOUT_MINUTES || '60') }}" in texte_ci, "timeout du job smoke inchangé"
    assert re.search(r"^  push:", texte_ci, re.MULTILINE), "CI sur push attendue"
    assert re.search(r"^  pull_request:", texte_ci, re.MULTILINE), "CI sur PR attendue"
    assert "pytest --tb=short -v" in texte_ci, "job test : pytest inchangé"
    assert "--require-hashes" in texte_ci, "job test : dépendances verrouillées inchangées"
    digest = re.search(r"python:3\.12-slim@sha256:[0-9a-f]{64}", texte_ci)
    assert digest, "digest pinné du job test attendu"
    # pipeline.yml n'est PAS touché par ce lot : son build reste froid
    # (la sonde horaire du lot 90 évite déjà l'essentiel des constructions).
    assert BUILD_COMMAND_CI not in _lire(REPO / ".github" / "workflows" / "pipeline.yml")


# ------------------------------------------------------------------- Docs


def test_guide_smoke_job_cache_diagnostic_et_geste() -> None:
    """GUIDE § 7 documente les trois acquis du lot : le cache (premier run
    froid qui écrit, suivis rapides), le diagnostic always() (« no space left
    on device » se lit), et LE GESTE — un re-run rejoue le COMMIT du run
    d'origine, il ne porte jamais les lots publiés depuis (pousser main)."""
    texte = _lire(GUIDE)
    for motif in ("type=gha", "no space left on device", "docker buildx ls", "COMMIT"):
        assert motif in texte, f"GUIDE : « {motif} » attendu (lot 106)"


def test_docs_lots_readme_agents_ligne_106() -> None:
    """La chaîne documentaire suit (pattern de chaque lot) : ligne 106 de
    LOTS.md, section README placée avant « Différences », carte AGENTS.md
    du CI mentionnant le cache."""
    lots = _lire(LOTS)
    assert re.search(r"^\| 106 \|", lots, re.MULTILINE), "LOTS.md : ligne 106 attendue"
    readme = _lire(README)
    idx_section = readme.find("lot 106")
    idx_diff = readme.find("## Différences par rapport à la version n8n d'origine")
    assert idx_section != -1, "README : section lot 106 attendue"
    assert idx_diff != -1 and idx_section < idx_diff, (
        "la section lot 106 précède « Différences » (ordre des lots)"
    )
    assert "cache GitHub Actions" in readme, "README : le mécanisme est nommé"
    agents = _lire(AGENTS)
    assert "cache" in agents and "type=gha" in agents, (
        "AGENTS.md : la carte CI mentionne le cache GHA"
    )
