"""Lot 93 — image de test complète : plus aucun fichier exigé par la suite
absent de /app (`make test` enfin vert de bout en bout).

Constat réel (état lot 92) : `make test` — la suite pytest tourne DANS
l'image de test (image de prod + Dockerfile.test, WORKDIR /app) — échoue sur
12 tests, tous de la même famille : des fichiers que la suite lit ou exécute
depuis /app n'y sont pas. L'inventaire de copie suivait les lots (54, 65, 66,
87, 88 : chaque fichier racine lu par un test finissait par une ligne COPY
dédiée), mais tout scripts/ — hors les deux vérificateurs du lot 52 — et
trois racines (.gitignore, AGENTS.md, GUIDE_EXPLOITATION.md) n'y sont jamais
entrés, et make n'y était pas installé (les recettes version/version-check
sautaient en image alors que la docstring lot 85 assume make « présent dans
l'image de test » — jamais concret ; le repro lot 87 dégradait PKG-04b/04c
en « constat limité » faute de make).

Correctif : `COPY scripts/ ./scripts/` + ligne dédiée pour les trois racines
+ `apk add make` dans l'image de TEST ; l'exclusion `scripts/*` et celle de
`.gitignore` sont levées du dockerignore de test (sans cela, un COPY serait
mort-né : le fichier exclu du contexte de build n'est copiable par personne).
L'image de PROD reste inchangée (.dockerignore exclut toujours scripts/ en
entier, contrat lot 52). Adaptations assumées : gardien lot 54 (_REQUIS à 9
entrées, justifications « jamais lu à la racine » retirées — devenues
fausses) et gardien lot 52 (scripts locaux désormais inclus au contexte).
Reproduction : scripts/repro_lot93_image_test_completude.py — le contenu de
/app est simulé depuis les deux Dockerfiles et les deux dockerignore (12/12
manques AVANT sur l'état lot 92, 0/12 APRÈS ; l'arbre matérialisé par --sim
relance la suite pytest entière : les 12 mêmes échecs que make test).

Contrats verrouillés ici :
1. les dix fichiers derrière les 12 échecs existent dans le dépôt, entrent
   dans le contexte de build de test et sont copiés par Dockerfile.test
   avant le chown (bits d'exécution compris, comme l'exige test_lot85) ;
2. le dockerignore de test n'exclut plus .gitignore ni scripts/*, mais les
   vrais secrets restent exclus (même périmètre que le lot 81) ;
3. make est installé dans l'image de test avant le passage en USER node et
   l'image de prod garde sa ligne apk exacte — sans make (périmètre minimal,
   contrat lot 52) ;
4. anti-dérive PKG-02 : tout scripts/<fichier> cité par les cinq docs est
   couvert par un COPY de Dockerfile.test — un nouveau script cité par la
   documentation entre automatiquement dans l'image (le garde lot 85 l'exige
   déjà dans le dépôt ; ici on l'exige DANS L'IMAGE, où la suite tourne).
"""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_DOCKERFILE_TEST = _ROOT / "Dockerfile.test"
_DOCKERFILE_PROD = _ROOT / "Dockerfile"
_DOCKERIGNORE_TEST = _ROOT / "Dockerfile.test.dockerignore"

# Les dix fichiers derrière les 12 échecs de make test (état lot 92) — le
# mapping constat par constat vit dans le docstring du repro lot 93.
_REQUIS_LOT93 = (
    "scripts/verif_egress_agent.sh",               # test_lot73 : présent + exécutable
    ".gitignore",                                   # test_lot81 : secrets annoncés
    "scripts/repro_lot81_fumee_outils.py",          # test_lot85 PKG-02 : présent
    "scripts/repro_lot82_reliqats_audit.py",        # test_lot85 PKG-02 : présent
    "scripts/repro_lot82_viewer.cjs",               # test_lot85 PKG-02 : présent
    "scripts/repro_lot84_bloquants_securite.py",    # test_lot85 : présent + relancé 0/5
    "scripts/repro_lot85_publication.py",           # test_lot85 : présent + relancé 0/3
    "scripts/repro_lot87_fichiers_release.py",      # test_lot87 : relancé 0/3
    "AGENTS.md",                                    # test_lot85 PKG-02 : doc lue dans /app
    "GUIDE_EXPLOITATION.md",                        # test_lot85 DOC : guide lu dans /app
)
_LIGNE_RACINES_LOT93 = "COPY .gitignore AGENTS.md GUIDE_EXPLOITATION.md ./"
_LIGNE_SCRIPTS_LOT93 = "COPY scripts/ ./scripts/"
# Lot 104 : bash rejoint make dans la même instruction apk de
# l'image de TEST — les tests exécutent les vraies étapes du workflow avec
# `bash -e` (GitHub les exécute avec bash) et Alpine n'embarque que busybox
# sh. La garde continue de verrouiller la ligne MOT POUR MOT (réalignée) ;
# l'image de PROD reste intouchée (contrat lot 52 inchangé).
_LIGNE_APK_MAKE = "RUN apk add --no-cache make bash"
_LIGNE_APK_PROD = (
    "RUN apk add --no-cache git tini python3 py3-pip openjdk21 maven gradle chromium ripgrep"
)

# Cinq docs balayés par la garde PKG-02 (test_lot85) — les mêmes ici.
_DOCS_PKG02 = (
    "README.md",
        "GUIDE_COMPLET.md",
    "LOTS.md",
    "AGENTS.md",
    "GUIDE_EXPLOITATION.md",
    "SECURITE_ADVERSARIALE.md",
)


# --------------------------------------------------------------- utilitaires
def _sources_copy(dockerfile: Path, apres: str | None = None) -> list[str]:
    """Sources des instructions COPY (destinée retirée) — moule lot 54 :
    lignes avec --from ignorées, destinée = dernier token s'il vaut « . »,
    commence par « ./ » ou « / »."""
    lignes = dockerfile.read_text(encoding="utf-8").splitlines()
    if apres is not None:
        for i, ligne in enumerate(lignes):
            if ligne.strip() == apres:
                lignes = lignes[i + 1 :]
                break
        else:
            raise AssertionError(f"marqueur introuvable dans {dockerfile.name} : {apres}")
    sources: list[str] = []
    for ligne in lignes:
        stripped = ligne.strip()
        if stripped.startswith("#") or not stripped.upper().startswith("COPY"):
            continue
        tokens = stripped.split()[1:]
        if any(t.startswith("--") for t in tokens):
            continue
        if tokens and (tokens[-1] == "." or tokens[-1].startswith("./") or tokens[-1].startswith("/")):
            tokens = tokens[:-1]
        sources.extend(tokens)
    return sources


def _couvert(sources: list[str], rel: str) -> bool:
    """Un COPY couvre-t-il ce chemin ? Dossiers par préfixe, fichiers exacts,
    globs par fnmatch (« requirements*.txt ») — moule lot 54."""
    for src in sources:
        if src.endswith("/"):
            if rel.startswith(src):
                return True
        elif fnmatch.fnmatch(rel, src):
            return True
    return False


def _inclus_contexte_test(rel: str) -> bool:
    """Dernier motif dockerignore gagnant (moule lot 54, fichier racine du
    contexte) — suffisant ici : aucun dossier élagué du dockerignore de test
    ne contient les chemins vérifiés (la subtilité scripts/* du lot 52 est
    couverte par son propre simulateur et ne joue plus : plus aucun motif)."""
    decision = True  # inclus par défaut (docker)
    for brut in _DOCKERIGNORE_TEST.read_text(encoding="utf-8").splitlines():
        ligne = brut.strip()
        if not ligne or ligne.startswith("#"):
            continue
        neg = ligne.startswith("!")
        pattern = ligne.lstrip("!").lstrip("/")
        if fnmatch.fnmatch(rel, pattern):
            decision = neg
    return decision


# ------------------------------------------------------------------ contrats
def test_les_dix_fichiers_des_echecs_entrent_dans_l_image_de_test() -> None:
    """Chaque fichier des 12 échecs existe dans le dépôt (bits d'exécution
    pour les scripts, comme l'exige test_lot85), entre dans le contexte de
    build de test et est copié par Dockerfile.test — lignes dédiées lot 93
    présentes et posées avant le chown (tests en USER node)."""
    text = _DOCKERFILE_TEST.read_text(encoding="utf-8")
    for ligne in (_LIGNE_RACINES_LOT93, _LIGNE_SCRIPTS_LOT93):
        assert ligne in text, f"ligne COPY lot 93 requise dans Dockerfile.test : {ligne}"
        assert text.index(ligne) < text.index("RUN chown -R node:node /app")
    sources = _sources_copy(_DOCKERFILE_TEST)
    for rel in _REQUIS_LOT93:
        fichier = _ROOT / rel
        assert fichier.is_file(), f"{rel} absent du dépôt"
        assert _inclus_contexte_test(rel), f"{rel} exclu du contexte de build de test"
        assert _couvert(sources, rel), f"{rel} non couvert par un COPY de Dockerfile.test"
        if rel.startswith("scripts/"):
            assert fichier.stat().st_mode & 0o111, f"{rel} non exécutable dans le dépôt"


def test_dockerignore_test_plus_d_exclusion_arbre_secrets_toujours_dehors() -> None:
    """Le dockerignore de test ne contient plus ni `.gitignore` ni
    `scripts/*` (l'exclusion rendait tout COPY mort-né) ; les vrais secrets
    restent exclus — même périmètre que le lot 81."""
    motifs = _DOCKERIGNORE_TEST.read_text(encoding="utf-8").splitlines()
    assert not any(ligne.strip() == ".gitignore" for ligne in motifs)
    assert not any(ligne.strip() == "scripts/*" for ligne in motifs)
    assert not any(ligne.strip() == "scripts/" for ligne in motifs)  # interdit lot 52
    # .git/ : exclusion de section (motif dossier, simulateur racine-only non
    # applicable à un chemin imbriqué — vérification à la manière lot 52).
    assert any(ligne.strip() == ".git/" for ligne in motifs)
    for rel in _REQUIS_LOT93 + ("scripts/check_env.py",):
        assert _inclus_contexte_test(rel), f"{rel} doit entrer dans le contexte de test"
    for secret in (
        ".env", ".env.agent", ".env.logs", ".env.production", ".env.staging",
        ".npmrc", "id_ed25519", "id_ecdsa", "id_rsa", "server.key",
        "cert.p12", "keystore.jks",
    ):
        assert not _inclus_contexte_test(secret), f"{secret} doit rester hors contexte"


def test_make_dans_image_test_absent_de_prod() -> None:
    """make et bash sont installés dans l'image de test (recettes version/
    version-check des tests lot 85, repro lot 87 complets — lot 93 ; bash
    pour les exécutions réelles des étapes du workflow, lot 104)
    avant le passage en USER node ; l'image de prod garde sa ligne apk
    EXACTE — sans make ni bash (périmètre minimal, contrat lot 52 inchangé)."""
    text_test = _DOCKERFILE_TEST.read_text(encoding="utf-8")
    assert _LIGNE_APK_MAKE in text_test, "ligne apk add make bash requise dans Dockerfile.test"
    assert text_test.index(_LIGNE_APK_MAKE) < text_test.index("USER node")
    text_prod = _DOCKERFILE_PROD.read_text(encoding="utf-8")
    assert _LIGNE_APK_PROD in text_prod, "la ligne apk de prod a dérivé (make ajouté ?)"


def test_garde_tout_script_cite_par_les_docs_est_dans_l_image() -> None:
    """Anti-dérive PKG-02 côté image : chaque `scripts/<fichier>` cité par
    les cinq docs est couvert par un COPY de Dockerfile.test. La garde lot 85
    exige le fichier dans le dépôt ; celle-ci l'exige DANS L'IMAGE — la suite
    y tourne (make test), un citation pendante y est un FileNotFoundError.
    Liste vide interdite (garde sur la garde) ; placeholders (« scripts/... »)
    exclus."""
    motif = re.compile(r"scripts/[A-Za-z0-9_][A-Za-z0-9_.\-]*")
    cites: set[str] = set()
    for doc in _DOCS_PKG02:
        texte = (_ROOT / doc).read_text("utf-8")
        cites.update(motif.findall(texte))
    cites = {c for c in cites if "..." not in c[len("scripts/") :]}
    assert cites, "aucune référence scripts/ trouvée : la garde ne garantirait rien"
    sources = _sources_copy(_DOCKERFILE_TEST)
    manquants = sorted(cite for cite in cites if not _couvert(sources, cite))
    assert manquants == [], f"scripts cités mais absents de l'image de test : {manquants}"
