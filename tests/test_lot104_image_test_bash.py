"""Lot 104 — make test sur l'image de test mourait sur 12 tests : les 4
exécutions du lot 101 ET les 8 de la sonde lot 103 (alors en subprocess
direct) : « FileNotFoundError: [Errno 2] No such file or directory: 'bash' »
(12 failed, 2645 passed, make: *** [test] Error 1).

CAUSE : l'image de test est Alpine (node:24.16.0-alpine3.22 — via l'image de
prod) et Dockerfile.test n'installait QUE make ; Alpine n'embarque que busybox
sh. Or les tests exécutent les VRAIES étapes du workflow avec `bash -e` —
GitHub les exécute avec bash, un autre shell ne serait pas fidèle. Le défaut
est la même famille que les lots 100 et 102 : un test ne présuppose ni
l'ABSENCE d'un binaire que le projet installe (lot 100), ni la PRÉSENCE d'un
module que le projet n'installe pas (lot 102), ni la DISPONIBILITÉ d'un binaire
que le contrat d'image n'assure pas (lot 104).

TROIS COUCHES de correction, chacune gardée ici :
  1. Dockerfile.test : `RUN apk add --no-cache make bash` (image de test
     uniquement — l'image de PROD garde sa ligne apk EXACTE, sans bash) ;
  2. le helper _execute du lot 101 (désormais réutilisé par la sonde lot 103)
     échoue BRUYAMMENT si bash manque — pytest.fail nommant le remède, PAS de
     skip silencieux, PAS de FileNotFoundError muet (testé ici par
     monkeypatch de shutil.which) ;
  3. GARDE DE DÉRIVE : tout binaire appelé par tests/*.py en premier élément
     d'une liste passée à subprocess.run/Popen/check_output/call/check_call
     doit être fourni par l'image de test — base (node/npm/npx/sh et applets
     busybox), `apk add` des DEUX Dockerfiles (table paquet → binaires),
     outils npm installés (docker/npm-tools). Un binaire hors image = échec
     nommant le fichier fautif : la classe de défaut est fermée pour la suite
     entière, pas seulement pour les 12 tests du constat (leçon lots
     100/102/104 — chaque vague de nouveaux tests reste sous le contrat
     d'image).
"""
from __future__ import annotations

import ast
import json
import shutil
from pathlib import Path

import pytest
from test_lot101_workflow_pipeline_env import _execute as _execute_lot101

REPO = Path(__file__).resolve().parent.parent
_TESTS = REPO / "tests"
_DOCKERFILE_TEST = REPO / "Dockerfile.test"
_DOCKERFILE_PROD = REPO / "Dockerfile"

_LIGNE_APK_TEST = "RUN apk add --no-cache make bash"
_LIGNE_APK_PROD = (
    "RUN apk add --no-cache git tini python3 py3-pip openjdk21 maven gradle chromium ripgrep"
)

# --- Contrat d'image : ce que la suite peut appeler --------------------------
#
# 1. Fournis par l'image de BASE (node:24-alpine : node/npm/npx + busybox, qui
#    expose sh/cat/echo/...) — liste close, extension consciente seulement.
_IMAGE_BASE = {"node", "npm", "npx", "sh", "cat", "echo", "busybox"}
# 2. Paquets `apk add` des deux Dockerfiles → binaires exposés (un paquet
#    inconnu de la table lève : la garde ne devine pas).
_TABLE_APK = {
    "git": {"git"},
    "tini": {"tini"},
    "python3": {"python3"},
    "py3-pip": {"pip3"},
    "openjdk21": {"java"},
    "maven": {"mvn"},
    "gradle": {"gradle"},
    "chromium": {"chromium"},
    "ripgrep": {"rg"},
    "make": {"make"},
    "bash": {"bash"},
    "openssl": {"openssl"},
}
# 3. Outils npm installés dans l'image (docker/npm-tools/package.json).
_TABLE_NPM = {
    "opencode-ai": {"opencode"},
    "ecc-universal": {"ecc"},
    "ecc-agentshield": {"agentshield"},
}

# Les formes d'appel sous surveillance (subprocess.<fonction>([binaire, ...])).
_FONCTIONS_SUBPROCESS = {"run", "Popen", "check_output", "call", "check_call"}


def _paquets_apk(texte: str) -> set[str]:
    """Paquets des instructions `RUN apk add` (hors commentaires ; --flags et
    continuations exclus ; épinglages pkg=version réduits au nom)."""
    paquets: set[str] = set()
    for ligne in texte.splitlines():
        epuree = ligne.strip()
        if epuree.startswith("#") or "apk add" not in epuree:
            continue
        for token in epuree.split("apk add", 1)[1].split():
            if token.startswith("-") or token == "\\":
                continue
            paquets.add(token.split("=", 1)[0])
    return paquets


def _binaires_image(repo: Path) -> set[str]:
    """L'ensemble autorisé, déduit des VRAIS fichiers du dépôt : base + apk
    (des deux Dockerfiles) + outils npm. Tout paquet/outil inconnu de la table
    lève — la table s'étend consciemment, jamais silencieusement."""
    autorises = set(_IMAGE_BASE)
    for nom in ("Dockerfile", "Dockerfile.test"):
        texte = (repo / nom).read_text(encoding="utf-8")
        paquets = _paquets_apk(texte)
        inconnus = paquets - set(_TABLE_APK)
        assert not inconnus, (
            f"{nom} installe des paquets inconnus de la table lot 104 "
            f"(compléter _TABLE_APK avec les binaires réellement exposés) : "
            f"{sorted(inconnus)}"
        )
        for paquet in paquets:
            autorises |= _TABLE_APK[paquet]
    paquet_npm = json.loads(
        (repo / "docker" / "npm-tools" / "package.json").read_text(encoding="utf-8")
    )
    outils = set(paquet_npm.get("dependencies", {}))
    inconnus_npm = outils - set(_TABLE_NPM)
    assert not inconnus_npm, (
        "docker/npm-tools/package.json installe des outils inconnus de la table "
        f"lot 104 (compléter _TABLE_NPM) : {sorted(inconnus_npm)}"
    )
    for outil in outils:
        autorises |= _TABLE_NPM[outil]
    return autorises


def _binaires_appelles(chemin: Path) -> list[str]:
    """Binaires passés en premier élément d'une liste à
    subprocess.run/Popen/check_output/call/check_call (AST : les formes
    dynamiques — variable, sys.executable, chaîne shell=True — sont hors
    périmètre ; la garde est un filet de dérive, pas un prouveur complet)."""
    arbre = ast.parse(chemin.read_text(encoding="utf-8"))
    trouves: list[str] = []
    for noeud in ast.walk(arbre):
        if not isinstance(noeud, ast.Call):
            continue
        func = noeud.func
        if not (
            isinstance(func, ast.Attribute) and func.attr in _FONCTIONS_SUBPROCESS
        ):
            continue
        if not noeud.args:
            continue
        premier = noeud.args[0]
        if isinstance(premier, ast.List) and premier.elts:
            elt = premier.elts[0]
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                trouves.append(Path(elt.value).name)
    return trouves


# --- 1. L'image de test fournit bash, la prod reste intouchée ----------------


def test_dockerfile_test_installe_make_et_bash_prod_intacte() -> None:
    """La ligne apk de l'image de TEST porte make ET bash (avant le passage en
    USER node) ; l'image de PROD garde sa ligne apk EXACTE — sans make ni bash
    (périmètre minimal, contrat lot 52 ; la ligne est aussi verrouillée mot
    pour mot par la garde lot 93, réalignée lot 104)."""
    texte_test = _DOCKERFILE_TEST.read_text(encoding="utf-8")
    assert _LIGNE_APK_TEST in texte_test, (
        "Dockerfile.test : la ligne apk make bash est requise (les tests "
        "exécutent les vraies étapes GitHub avec bash -e)"
    )
    assert texte_test.index(_LIGNE_APK_TEST) < texte_test.index("USER node"), (
        "l'apk doit s'exécuter en root (avant USER node)"
    )
    texte_prod = _DOCKERFILE_PROD.read_text(encoding="utf-8")
    assert _LIGNE_APK_PROD in texte_prod, "la ligne apk de prod a dérivé"
    assert "bash" not in _paquets_apk(texte_prod), (
        "l'image de PROD n'installe pas bash (l'agent ne lance pas d'étapes GitHub)"
    )


# --- 2. La garde _execute échoue bruyamment sans bash ------------------------


def test_execute_echoue_bruyamment_sans_bash(monkeypatch, tmp_path) -> None:
    """Sans bash dans le PATH, _execute doit pytest.fail EN NOMMANT LE REMÈDE
    (pas de FileNotFoundError muet, pas de skip silencieux) — comportement
    prouvé en neutralisant shutil.which, pas en lisant le texte du helper."""
    reel_which = shutil.which
    monkeypatch.setattr(
        shutil, "which", lambda nom: None if nom == "bash" else reel_which(nom)
    )
    with pytest.raises(pytest.fail.Exception) as attrape:
        _execute_lot101("echo ok", tmp_path, {"PATH": "/usr/bin:/bin"})
    assert "bash requis par ce test (apk add bash dans Dockerfile.test)" in str(
        attrape.value
    ), "l'échec doit nommer le remède exact"
    assert not (tmp_path / "step.sh").exists(), (
        "la garde doit précéder toute écriture/exécution"
    )


def test_sonde_reutilise_le_meme_helper_execute() -> None:
    """La sonde lot 103 n'instancie PLUS son propre subprocess bash : elle
    passe par _execute du lot 101 (une seule garde — sinon une nouvelle forme
    d'appel réintroduirait le FileNotFoundError silencieux)."""
    source = (_TESTS / "test_lot103_sonde_gitlab_stdin.py").read_text(
        encoding="utf-8"
    )
    assert (
        "from test_lot101_workflow_pipeline_env import _execute, _lire_workflow"
        in source
    ), "la sonde doit réutiliser le helper _execute du lot 101"
    assert '"bash"' not in source, (
        "la sonde ne doit plus référencer bash en direct (la garde est dans "
        "_execute)"
    )


# --- 3. Garde de dérive : tout binaire appelé par tests/ existe en image -----


def _docker_optionnel_hors_image_test(chemin: Path, binaire: str) -> bool:
    """Exception STRICTE pour le test Docker d'intégration, opt-in hors image.

    Le binaire docker n'est pas disponible dans Dockerfile.test et ne doit pas
    être ajouté à l'image pour un test désactivé par défaut. Une modification
    qui retire la garde opt-in fera échouer cette vérification.
    """
    if binaire != "docker" or chemin.name != "test_omniroute_relay_runtime.py":
        return False
    source = chemin.read_text(encoding="utf-8")
    assert '_ENABLED = os.environ.get("OPENCODE_RELAY_DOCKER_TEST") == "1"' in source
    assert "pytestmark = pytest.mark.skipif(" in source
    assert "not _ENABLED" in source
    assert '"--pull", "never"' in source
    return True


def test_garde_derive_binaires_disponibles_dans_image_test() -> None:
    """Balaye tests/*.py, relève les binaires en premier élément de liste des
    appels subprocess (run/Popen/check_output/call/check_call) et exige chacun
    fourni par l'image de test (base, apk add des deux Dockerfiles, outils
    npm). Message de dérive : « tests/X.py appelle <binaire> absent de
    l'image de test (leçon lots 100/102/104) »."""
    autorises = _binaires_image(REPO)
    derives: list[str] = []
    for chemin in sorted(_TESTS.glob("test_*.py")):
        relatif = chemin.relative_to(REPO)
        for binaire in _binaires_appelles(chemin):
            if binaire not in autorises and not _docker_optionnel_hors_image_test(chemin, binaire):
                derives.append(
                    f"{relatif} appelle {binaire} absent de l'image de test (leçon lots 100/102/104)"
                )
    assert not derives, "dérives hors contrat d'image :\n" + "\n".join(derives)


def test_bash_est_bien_au_contrat_de_l_image() -> None:
    """Ancre du lot 104 : si bash disparaissait un jour de Dockerfile.test,
    la garde de dérive ci-dessus casserait sur chaque test appelant bash — ce
    test fait échouer LA CAUSE avant ses symptômes, avec le même vocabulaire
    que le lot (apk add bash dans Dockerfile.test)."""
    paquets = _paquets_apk(_DOCKERFILE_TEST.read_text(encoding="utf-8"))
    assert "bash" in paquets, (
        "Dockerfile.test : bash est sorti du contrat d'image "
        "(apk add bash dans Dockerfile.test — leçon lot 104)"
    )
    assert "make" in paquets, "make reste requis (garde lot 93)"


def test_openssl_est_au_contrat_de_l_image_de_test_uniquement() -> None:
    """Les recettes V2-L10A/L13 génèrent de vrais certificats TLS locaux."""
    texte_test = _DOCKERFILE_TEST.read_text(encoding="utf-8")
    assert "openssl" in _paquets_apk(texte_test), (
        "Dockerfile.test : openssl requis pour les certificats des forges de recette"
    )
    assert "openssl" in _binaires_image(REPO)
    assert texte_test.index("RUN apk add --no-cache openssl") < texte_test.index("USER node")
    assert "openssl" not in _paquets_apk(_DOCKERFILE_PROD.read_text(encoding="utf-8"))
