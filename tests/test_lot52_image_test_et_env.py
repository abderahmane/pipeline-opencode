"""Lot 52 — image de test cohérente avec la suite + variables compose reconnues.

Deux corrections livrées ensemble, toutes deux observées en conditions réelles :

1. `make test` (image Dockerfile.test) échouait à la COLLECTE pytest :
   « FileNotFoundError: /app/scripts/check_env.py » et
   « /app/scripts/check_docker_coherence.py » — Dockerfile.test.dockerignore
   excluait `scripts/` en entier (écrit avant que les lots 34/46 n'ajoutent
   ces vérificateurs, que la suite charge au niveau module via importlib) et
   Dockerfile.test ne les copiait pas. Le contrat est verrouillé par des
   tests qui simulent la sémantique docker (dernier motif gagnant, dossier
   élagué = ré-inclusion impossible) : la forme `scripts/*` + `!` est
   obligatoire, la forme `scripts/` nue rendrait le `!` inopérant.

2. `check_env.py` signalait « variable inconnue (faute de frappe ?) :
   REPOS_DIR » alors que cette variable est lue par les trois fichiers
   docker-compose*.yml (`${REPOS_DIR:-./data}`) — la poser dans le .env est
   le mécanisme prévu (docker compose charge lui-même le .env de la racine).
   Les variables substituées par les compose du projet sont désormais
   reconnues ; une vraie inconnue reste signalée.

Lot 93 (adaptation assumée) : tout scripts/ entre désormais dans l'image de
   test (garde PKG-02 du lot 85 : tout script cité par les cinq docs doit
   exister DANS L'IMAGE, la suite y tournant via make test ; repros 84/85/87
   s'y exécutant) — les scripts dits « locaux » (upgrade-opencode.sh,
   pin-apk-versions.sh) sont donc inclus au contexte et au COPY scripts/ du
   Dockerfile.test. L'interdit historique sur la forme `scripts/` nue reste
   pertinent (aucun motif du tout la satisfait désormais) ; l'image de PROD,
   elle, garde scripts/ exclu en entier (contrat inchangé ci-dessous).
"""
from __future__ import annotations

import fnmatch
import importlib.util
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "check_env.py"
_EXAMPLE = _ROOT / ".env.example"
_DOCKERIGNORE_TEST = _ROOT / "Dockerfile.test.dockerignore"
_DOCKERIGNORE_PROD = _ROOT / ".dockerignore"
_DOCKERFILE_TEST = _ROOT / "Dockerfile.test"

# Chargement par chemin : scripts/ n'est pas un paquet (pas de __init__.py).
# Le module DOIT être enregistré dans sys.modules avant exec_module, sinon les
# dataclasses à annotations différées ne retrouvent pas leur module.
_spec = importlib.util.spec_from_file_location("check_env_lot52", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_env = importlib.util.module_from_spec(_spec)
sys.modules["check_env_lot52"] = check_env
_spec.loader.exec_module(check_env)


# ----------------------------------------------------------- sémantique docker
def _dockerignore_decides(patterns: list[str], path: str) -> bool:
    """Décision docker pour un chemin du contexte, miroir des règles réelles :
    dernier motif qui matche gagne ; « ! » ré-inclut SAUF sous un dossier
    élagué (« scripts/ » nu élague tout son contenu, le « ! » est alors sans
    effet) ; « scripts/* » n'exclut que les enfants, le « ! » redevient
    efficace. Simulateur volontairement minimal : suffisant pour ce contrat.
    """
    included = True
    pruned_dirs: set[str] = set()
    for raw in patterns:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:].strip()
        line = line.lstrip("/")
        matches = False
        if line.endswith("/"):
            base = line[:-1]
            matches = path == base or path.startswith(base + "/")
            if matches and not negate:
                pruned_dirs.add(base)
        else:
            matches = fnmatch.fnmatch(path, line)
        if matches:
            if negate and any(path.startswith(d + "/") for d in pruned_dirs):
                continue  # dossier parent élagué : ré-inclusion sans effet
            # Sans « ! » : règle d'exclusion -> inclus=False ; avec « ! » :
            # règle de ré-inclusion -> inclus=True.
            included = negate
    return included


def _patterns(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


_VERIFICATEURS = ("scripts/check_env.py", "scripts/check_docker_coherence.py")
_SCRIPTS_LOCAUX = ("scripts/upgrade-opencode.sh", "scripts/pin-apk-versions.sh")


# ------------------------------------------------- contrat image de test (1)
def test_contexte_test_image_garde_les_verificateurs() -> None:
    """Les deux vérificateurs ENTRENT dans le contexte de l'image de test —
    et, depuis le lot 93, tout scripts/ avec eux (garde PKG-02 lot 85 : tout
    script cité par les cinq docs doit exister dans l'image, la suite y
    tournant via make test ; les repros 84/85/87 s'y exécutent). La forme
    `scripts/` nue reste interdite (elle rendrait un `!` inopérant — c'est le
    bug d'origine)."""
    patterns = _patterns(_DOCKERIGNORE_TEST)
    assert not any(
        line.strip() == "scripts/" for line in patterns
    ), "scripts/ nu élague le dossier : les ! ne ré-incluraient rien"
    for name in _VERIFICATEURS + _SCRIPTS_LOCAUX:
        assert _dockerignore_decides(patterns, name), f"{name} exclu du contexte de test"


def test_dockerfile_test_copie_les_verificateurs_avant_chown() -> None:
    """Dockerfile.test copie explicitement les deux vérificateurs, avant le
    `RUN chown -R node:node /app` (sinon fichiers root pour des tests en node)."""
    text = _DOCKERFILE_TEST.read_text(encoding="utf-8")
    line = "COPY scripts/check_env.py scripts/check_docker_coherence.py ./scripts/"
    assert line in text
    assert text.index(line) < text.index("RUN chown -R node:node /app")


def test_dockerignore_prod_toujours_sans_scripts() -> None:
    """L'image de PROD garde son périmètre minimal : scripts/ exclu en entier,
    aucune ré-inclusion — les vérificateurs ne concernent que l'image de test."""
    patterns = _patterns(_DOCKERIGNORE_PROD)
    assert any(line.strip() == "scripts/" for line in patterns)
    assert not any(line.strip().startswith("!scripts/") for line in patterns)
    for name in _VERIFICATEURS + _SCRIPTS_LOCAUX:
        assert not _dockerignore_decides(patterns, name), f"{name} doit rester hors image prod"


# -------------------------------------- variables compose reconnues (2)
def test_variables_compose_reconnues_fichiers_reels(tmp_path: Path) -> None:
    """Sur les compose RÉELS du projet : REPOS_DIR extrait, et un .env qui le
    pose n'est plus signalé « inconnue (faute de frappe ?) »."""
    assert "REPOS_DIR" in check_env.read_compose_variables(_ROOT)
    env = tmp_path / ".env"
    env.write_text("REPOS_DIR=./mes_repos\n", encoding="utf-8")
    report = check_env.build_report(env, _EXAMPLE)  # compose_dir = racine réelle
    assert report.unknown == []
    assert not any("REPOS_DIR" in w for w in check_env.other_warnings(report))


def test_inconnue_reste_signalee(tmp_path: Path) -> None:
    """La reconnaissance ne masque pas une vraie faute de frappe."""
    env = tmp_path / ".env"
    env.write_text("REPOS_DIR=./mes_repos\nTOTALLYY_UNKNOWN_VAR=1\n", encoding="utf-8")
    report = check_env.build_report(env, _EXAMPLE)
    assert report.unknown == ["TOTALLYY_UNKNOWN_VAR"]


def test_formes_de_substitution_compose(tmp_path: Path) -> None:
    """${VAR}, ${VAR:-defaut}, ${VAR?erreur}, forme nue $VAR — et seuls les
    fichiers docker-compose*.yml sont lus (pas un .bak, pas un .txt)."""
    compose = tmp_path / "compose"
    compose.mkdir()
    (compose / "docker-compose.fait.yml").write_text(
        "image: img:${VER:-1.0}\n"
        "volumes:\n"
        "  - ${REPOS_DIR:-./data}:/data\n"
        "environment:\n"
        "  - TOKEN=${AGENT_RUNNER_TOKEN:?manquant}\n"
        "  - B=${NUDE_VAR}\n"
        "  - C=$BARE\n",
        encoding="utf-8",
    )
    (compose / "docker-compose.yml.bak").write_text("${PAS_UN_COMPOSE}\n", encoding="utf-8")
    (compose / "notes.txt").write_text("$PAS_UN_COMPOSE_NON_PLUS\n", encoding="utf-8")
    names = check_env.read_compose_variables(compose)
    assert {"VER", "REPOS_DIR", "AGENT_RUNNER_TOKEN", "NUDE_VAR", "BARE"} <= names
    assert "PAS_UN_COMPOSE" not in names
    assert "PAS_UN_COMPOSE_NON_PLUS" not in names


def test_compose_absent_tolerant_et_autres_controles_intacts(tmp_path: Path) -> None:
    """Dossier compose absent : aucune exception, détection d'inconnue et
    contrôles obligatoires inchangés ; REPOS_DIR n'apparaît dans aucun
    avertissement."""
    env = tmp_path / ".env"
    env.write_text(
        "REPOS_DIR=./mes_repos\nGITLAB_TOKEN=glpat-x\nTELEGRAM_BOT_TOKEN=1:a\n"
        "MODEL_DEV=m\nMODEL_FIX=m\nTOTALLYY_UNKNOWN_VAR=1\n",
        encoding="utf-8",
    )
    report = check_env.build_report(env, _EXAMPLE, compose_dir=tmp_path / "absent")
    # Compose absent -> REPOS_DIR redevient inconnue (aucune exception levée
    # pour autant) ; la vraie faute de frappe reste signalée.
    assert report.unknown == ["REPOS_DIR", "TOTALLYY_UNKNOWN_VAR"]
    assert check_env.blocking_issues(report) == []
