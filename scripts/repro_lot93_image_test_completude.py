#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 93, image de test complète) — état lot 92.

Constat réel : `make test` (la suite pytest tourne DANS l'image de test —
image de prod + Dockerfile.test, WORKDIR /app) échoue sur 12 tests, tous de la
même famille : des fichiers que la suite lit ou exécute depuis /app n'y sont
pas. L'inventaire de copie de l'image de test a suivi les lots (54, 65, 66,
87, 88 : chaque fichier racine lu par un test a fini par une ligne COPY
dédiée), mais tout le dossier scripts/ — hors les deux vérificateurs du lot
52 — et trois racines (AGENTS.md, GUIDE_EXPLOITATION.md, .gitignore) n'y sont
jamais entrés, et make n'y est pas installé.

Les 12 échecs de make test (état lot 92) et les constats du repro :
  test_lot73 (présence + exécutable verif_egress_agent.sh)   -> SCRIPT_EGRESS
  test_lot81 (.gitignore couvre les secrets annoncés)        -> GITIGNORE
  test_lot85 (repro_lot81 cité présent)                      -> REPRO81
  test_lot85 (repro_lot82_reliqats_audit cité présent)       -> REPRO82PY
  test_lot85 (repro_lot82_viewer.cjs cité présent)           -> REPRO82CJS
  test_lot85 (repro_lot84 présent ET relancé 0/5)            -> REPRO84
  test_lot85 (repro_lot85 présent ET relancé 0/3)            -> REPRO85
  test_lot87 (repro_lot87 relancé 0/3)                       -> REPRO87
  test_lot85 (garde PKG-02 lit AGENTS.md depuis /app)        -> AGENTS
  test_lot85 (DOC lit GUIDE_EXPLOITATION.md depuis /app)     -> GUIDE
  test_lot85 (recettes make sautées en image) + repro_lot87
  (constat PKG-04c dégradé « make indisponible »)            -> MAKE
  cause racine : Dockerfile.test.dockerignore exclut encore
  .gitignore et scripts/* — même un COPY serait mort-né      -> CONTEXTE

Méthode : le contenu de /app est SIMULÉ à partir des deux Dockerfiles de la
racine sondée — sources des COPY de prod (après `WORKDIR /app`, destinées hors
/app exclues : /opt, /tmp) et de test, filtrées par la sémantique dockerignore
réelle (dernier motif gagnant, « ! » sans effet sous un dossier élagué —
simulateur du lot 52). Les constats sont mesurés sur cette simulation, pas
devinés : `--sim DEST` matérialise l'arbre (bits d'exécution préservés) pour
relancer la suite pytest dedans, exactement comme dans l'image. Aucun docker,
aucun réseau, aucun root.

Exécution : python3 scripts/repro_lot93_image_test_completude.py [racine] [--sim DEST]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT)
Sortie :    N/12 manques prouvés — attendu 12/12 AVANT correctif, 0/12 APRÈS.
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import sys
from pathlib import Path

_args = sys.argv[1:]
_SIM: Path | None = None
if "--sim" in _args:
    _i = _args.index("--sim")
    _SIM = Path(_args[_i + 1])
    del _args[_i : _i + 2]
RACINE = Path(
    _args[0] if _args else (os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent)
).resolve()

DEFAUTS: list[str] = []


def constat(id_: str, present: bool, preuve: str) -> None:
    """present=True = DÉFAUT (comportement d'avant lot 93), False = corrigé."""
    if present:
        DEFAUTS.append(id_)
        print(f"[DÉFAUT] {id_} : {preuve}")
    else:
        print(f"[corrigé] {id_} : {preuve}")


# ---------------------------------------------------- simulation du contenu /app
def _copies(dockerfile: Path, apres: str | None = None) -> list[str]:
    """Sources des COPY qui alimentent /app (destinée « . », « ./… » ou /app…).

    `apres` : ne considérer que les lignes suivant la première ligne égale à ce
    marqueur (ex. `WORKDIR /app` pour l'image de prod). Les COPY vers /opt ou
    /tmp (outillage de l'image, pas l'arbre vu par la suite) sont exclus ; les
    lignes avec --from sont ignorées.
    """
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
        if any(t.startswith("--") for t in tokens) or len(tokens) < 2:
            continue
        dest = tokens[-1]
        base = dest[:-1] if dest.endswith("/") else dest
        if base == "." or base == "/app" or base.startswith("./") or base.startswith("/app/"):
            sources.extend(tokens[:-1])
    return sources


def _couvert(sources: list[str], rel: str) -> bool:
    for src in sources:
        if any(c in src for c in "*?["):
            if fnmatch.fnmatch(rel, src):
                return True
        elif src.endswith("/"):
            if rel.startswith(src):
                return True
        elif rel == src:
            return True
    return False


def _inclus(patterns: list[str], path: str) -> bool:
    """Décision dockerignore : dernier motif gagnant ; « ! » ré-inclut SAUF
    sous un dossier élagué (simulateur minimal du lot 52, suffisant ici)."""
    inclus = True
    elagues: set[str] = set()
    for brut in patterns:
        ligne = brut.strip()
        if not ligne or ligne.startswith("#"):
            continue
        neg = ligne.startswith("!")
        if neg:
            ligne = ligne[1:].strip()
        ligne = ligne.lstrip("/")
        if ligne.endswith("/"):
            base = ligne[:-1]
            matche = path == base or path.startswith(base + "/")
            if matche and not neg:
                elagues.add(base)
        else:
            matche = fnmatch.fnmatch(path, ligne)
        if matche:
            if neg and any(path.startswith(d + "/") for d in elagues):
                continue
            inclus = neg
    return inclus


def _fichiers_depot(racine: Path) -> list[str]:
    """Tous les fichiers suivis du dépôt (chemins relatifs), caches omis."""
    hors = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", "node_modules", ".venv", "venv"}
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(racine):
        dirnames[:] = [d for d in dirnames if d not in hors]
        for nom in filenames:
            out.append((Path(dirpath) / nom).relative_to(racine).as_posix())
    return out


_DOCKERFILE = RACINE / "Dockerfile"
_DOCKERFILE_TEST = RACINE / "Dockerfile.test"

_SOURCES_PROD = _copies(_DOCKERFILE, apres="WORKDIR /app")
_SOURCES_TEST = _copies(_DOCKERFILE_TEST)
_IGNORE_PROD = (_DOCKERFILE.parent / ".dockerignore").read_text(encoding="utf-8").splitlines()
_IGNORE_TEST = (RACINE / "Dockerfile.test.dockerignore").read_text(encoding="utf-8").splitlines()


def _dans_image_test(rel: str) -> bool:
    """Le fichier rel existe-t-il dans /app de l'image de test ? Image de prod
    (sources prod après WORKDIR /app, contexte .dockerignore) + ajout de test
    (sources Dockerfile.test, contexte Dockerfile.test.dockerignore)."""
    prod = _couvert(_SOURCES_PROD, rel) and _inclus(_IGNORE_PROD, rel)
    test = _couvert(_SOURCES_TEST, rel) and _inclus(_IGNORE_TEST, rel)
    return prod or test


# ------------------------------------------------------------------- constats
EXIGES = (
    ("SCRIPT_EGRESS", "scripts/verif_egress_agent.sh",
     "test_lot73 : script de vérification egress présent et exécutable dans /app"),
    ("GITIGNORE", ".gitignore",
     "test_lot81 : couverture des secrets annoncés lue à la racine de /app"),
    ("REPRO81", "scripts/repro_lot81_fumee_outils.py",
     "test_lot85 PKG-02 : repro cité présent (et exécutable) dans /app"),
    ("REPRO82PY", "scripts/repro_lot82_reliqats_audit.py",
     "test_lot85 PKG-02 : repro cité présent (et exécutable) dans /app"),
    ("REPRO82CJS", "scripts/repro_lot82_viewer.cjs",
     "test_lot85 PKG-02 : repro cité présent (et exécutable) dans /app"),
    ("REPRO84", "scripts/repro_lot84_bloquants_securite.py",
     "test_lot85 : repro présent ET relancé (0/5) depuis /app"),
    ("REPRO85", "scripts/repro_lot85_publication.py",
     "test_lot85 : repro présent ET relancé (0/3) depuis /app"),
    ("REPRO87", "scripts/repro_lot87_fichiers_release.py",
     "test_lot87 : repro relancé (0/3) depuis /app"),
    ("AGENTS", "AGENTS.md",
     "test_lot85 PKG-02 : la garde lit les 5 docs (dont AGENTS.md) depuis /app"),
    ("GUIDE", "GUIDE_EXPLOITATION.md",
     "test_lot85 DOC : guide présent et exact, lu depuis /app"),
)


def main() -> int:
    for id_, rel, pourquoi in EXIGES:
        present = _dans_image_test(rel)
        source = RACINE / rel
        executable = source.is_file() and bool(source.stat().st_mode & 0o111)
        constat(
            id_,
            not (present and (executable or not rel.startswith("scripts/"))),
            f"{rel} absent de /app (image de test) — {pourquoi}"
            if not present
            else f"{rel} présent mais non exécutable dans /app — {pourquoi}"
            if not executable and rel.startswith("scripts/")
            else f"{rel} est dans /app : {pourquoi}",
        )

    # MAKE : les recettes version/version-check (tests lot 85, dont la
    # docstring assume make « présent dans l'image de test ») sautent en image
    # et le repro lot 87 dégrade ses constats PKG-04b/04c faute de make.
    apk_make = any(
        re.search(r"^RUN apk add .*\bmake\b", ligne.strip())
        for ligne in _DOCKERFILE_TEST.read_text(encoding="utf-8").splitlines()
    )
    constat(
        "MAKE",
        not apk_make,
        "aucun « apk add make » dans Dockerfile.test : recettes make sautées en "
        "image (tests lot 85), repro lot 87 aux constats dégradés"
        if not apk_make
        else "make installé dans l'image de test : recettes et repro lot 87 complets",
    )

    # CONTEXTE : cause racine — même un COPY serait mort-né si le dockerignore
    # de test élage encore .gitignore ou scripts/* (dernier motif gagnant).
    exclu_gitignore = not _inclus(_IGNORE_TEST, ".gitignore")
    exclu_scripts = not _inclus(_IGNORE_TEST, "scripts/verif_egress_agent.sh")
    constat(
        "CONTEXTE",
        exclu_gitignore or exclu_scripts,
        "Dockerfile.test.dockerignore élage encore "
        + (" .gitignore" if exclu_gitignore else "")
        + (" et scripts/*" if exclu_scripts else "")
        + " : le contexte de build ne contient pas ces fichiers, un COPY ne "
        "peut pas les copier"
        if exclu_gitignore or exclu_scripts
        else ".gitignore et scripts/* entrent dans le contexte de build de test",
    )

    if _SIM is not None:
        n = _materialiser(_SIM)
        print(f"\narbre /app simulé : {_SIM} ({n} fichiers)")

    print(f"\n{len(DEFAUTS)}/12 manques prouvés : {', '.join(DEFAUTS) if DEFAUTS else 'aucun'}")
    return 0


def _materialiser(dest: Path) -> int:
    """Matérialise /app simulé (bits d'exécution préservés) pour pytest."""
    n = 0
    for rel in _fichiers_depot(RACINE):
        if not _dans_image_test(rel):
            continue
        cible = dest / rel
        cible.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(RACINE / rel, cible)
        n += 1
    return n


if __name__ == "__main__":
    raise SystemExit(main())
