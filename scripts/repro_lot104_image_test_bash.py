#!/usr/bin/env python3
"""Reproduction PRÉALABLE (lot 104 : l'image de test fournit bash — re-publié
en lot propre après la double publication du lot 103).

Constat (opérateur) : make test sur l'image de test échouait sur 12 tests —
« FileNotFoundError: [Errno 2] No such file or directory: 'bash' » (12 failed,
2645 passed, 2 skipped, make: *** [test] Error 1) : les 4 tests d'exécution du
lot 101 (helper _execute) ET les 8 de la sonde lot 103 (module alors en
subprocess direct). L'image de test est Alpine (node:24.16.0-alpine3.22, via
l'image de prod) et Dockerfile.test n'installait que make ; les tests
exécutent les vraies étapes du workflow avec `bash -e` (GitHub les exécute
avec bash : un autre shell ne serait pas fidèle) et Alpine n'embarque que
busybox sh. Même famille que les lots 100/102 : un test ne présuppose pas son
environnement — ici, un binaire que le contrat d'image n'assure pas.

CONTEXTE lot 104 : le correctif avait d'abord été publié en queue du lot 103
APRÈS une première livraison du lot 103 (défauts 1+2) SOUS LE MÊME NOM de
patch — l'opérateur, ayant appliqué la première mouture, voyait encore
l'échec. Un artefact de livraison ne se remplace jamais sous le même nom :
le lot 104 re-publie le correctif en lot propre, patch nommé distinctement,
applicable sur l'état lot 103.

Cinq constats, sans réseau, sans sudo, sans docker :
  1. IMAGE-BASH      Dockerfile.test contient la ligne RUN apk make bash (structurel)
  2. GARDE-EXECUTE   _execute (lot 101) échoue bruyamment si bash        (structurel)
                     manque : « bash requis par ce test (apk add bash
                     dans Dockerfile.test) » — pas de skip silencieux
  3. GARDE-DERIVE    un test tests/test_lot104_*.py balaye les         (structurel)
                     binaires subprocess de tests/*.py contre le
                     contrat d'image (leçon lots 100/102/104)
  4. EXEC-CONTRAT    PREUVE D'EXÉCUTION : pytest ciblé sur les douze  (réel)
                     tests du constat (4 lot 101 + 8 sonde lot 103),
                     dans un banc dont le PATH est fidèle AU CONTRAT
                     de l'arbre (tous les binaires de l'hôte SAUF
                     bash si Dockerfile.test ne l'installe pas ; avec
                     si l'arbre l'installe) — l'arbre défectueux meurt
                     sur 12 FileNotFoundError muets (la traceback
                     exacte de l'opérateur), l'arbre corrigé passe
                     entière
  5. REMEDE-NOMME    PREUVE D'EXÉCUTION : le MÊME banc SANS bash forcé
                     — si l'exécution échoue, elle doit nommer le
                     remède (pytest.fail « bash requis par ce test
                     (apk add bash dans Dockerfile.test) »), jamais un
                     FileNotFoundError silencieux

Sortie : N/5 défauts prouvés — attendu 5/5 AVANT correctif (état lot 103,
défauts 1+2 : Dockerfile.test sans bash, _execute sans garde, garde de dérive
absente, 12 échecs FileNotFoundError muets), 0/5 APRÈS. Exit 1 tant qu'un
défaut subsiste.

Exécution : python3 scripts/repro_lot104_image_test_bash.py [racine]
            (défaut : la racine du dépôt contenant ce script, ou REPRO_ROOT ;
             REPRO_VERBEUX=1 ajoute la sortie pytest complète des preuves)
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

LIGNE_APK_TEST = "RUN apk add --no-cache make bash"
GARDE_EXECUTE = "bash requis par ce test (apk add bash dans Dockerfile.test)"
GARDE_DERIVE = "absent de l'image de test (leçon lots 100/102/104)"
MUTUEL = "No such file or directory: 'bash'"

# Les douze tests d'exécution du constat opérateur (bash -e) : les 4 du lot
# 101 (test_generation_env_vide_n_ecrit_pas_set_var_ligne_exacte,
# test_generation_env_mode_600_et_aucun_secret_en_sortie,
# test_generation_env_variables_absentes_defauts_du_code,
# test_allowed_authors_obligatoire_premier_pas) ET les 8 de la sonde
# lot 103 (7 cas paramétrés test_sonde_todo_par_cas[*] +
# test_jeton_ne_transite_que_par_en_tete_private_token).
MOTS_CLES = (
    "generation_env or allowed_authors or sonde_todo_par_cas or "
    "jeton_ne_transite"
)
TESTS_CIBLES = (
    "tests/test_lot101_workflow_pipeline_env.py "
    "tests/test_lot103_sonde_gitlab_stdin.py"
)

# Banc hermétique : les tests passent leur env SANS PATH (ou avec un PATH
# sans bash sur l'arbre défectueux) — un fils retomberait alors sur le repli
# os.defpath (« :/bin:/usr/bin ») de CPython, où l'HÔTE a bash. Chaque banc
# matérialise donc SON repli : un mini-plugin (chargé par pytest via
# PYTHONPATH) pose os.defpath = LE BANC — l'image de test n'a aucun
# répertoire de repli autre que son propre PATH : sur l'arbre défectueux le
# repli (sans bash) ne trouve rien, sur l'arbre corrigé il trouve le bash
# fourni par apk add.
PLUGIN_NOM = "plugin104_banc_herm"


def _lire(racine: Path, relatif: str) -> str | None:
    chemin = racine / relatif
    return chemin.read_text(encoding="utf-8") if chemin.is_file() else None


def _contrat_fournit_bash(racine: Path) -> bool:
    texte = _lire(racine, "Dockerfile.test")
    return texte is not None and any(
        ligne.strip().startswith("RUN") and LIGNE_APK_TEST in ligne
        for ligne in texte.splitlines()
    )


def _banc(dossier: Path, avec_bash: bool) -> str:
    """Un PATH hermétique : chaque exécutable de /usr/bin et /bin est lié,
    SAUF bash quand avec_bash est faux (l'hôte en a un — l'image de test
    défectueuse non) ; avec_bash matérialise le `apk add bash` d'un arbre
    corrigé : le bash vient du CONTRAT de l'arbre, jamais du hasard de
    l'hôte. bashbug/rbash restent toujours exclus."""
    bin_dir = dossier / ("bin-avec-bash" if avec_bash else "bin-sans-bash")
    bin_dir.mkdir(parents=True, exist_ok=True)
    exclus = {"bashbug", "rbash"} | (set() if avec_bash else {"bash"})
    for source in ("/usr/bin", "/bin"):
        racine_bin = Path(source)
        if not racine_bin.is_dir():
            continue
        for entree in racine_bin.iterdir():
            nom = entree.name
            if nom in exclus or not os.access(entree, os.X_OK):
                continue
            cible = bin_dir / nom
            if not cible.exists():
                try:
                    cible.symlink_to(entree)
                except OSError:
                    pass
    return str(bin_dir)


def _pytest_cible(racine: Path, banc: str) -> subprocess.CompletedProcess[str]:
    """pytest ciblé sur les douze tests d'exécution du constat, dans l'arbre
    sondé, avec le banc en PATH et le repli os.defpath = LE BANC (plugin
    embarqué par variante) : aucun réseau ; l'interpréteur est celui du
    repro — l'environnement conforme au contrat requirements-dev."""
    plugin_dir = Path(banc).parent / "plugin"
    plugin_dir.mkdir(exist_ok=True)
    (plugin_dir / f"{PLUGIN_NOM}.py").write_text(
        "# Repro lot 104 : le repli des subprocess sans PATH est "
        f"LE BANC ({banc}) — pas « :/bin:/usr/bin » de l'hôte.\n"
        "import os\n\n"
        f"os.defpath = {banc!r}\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PATH": banc, "PYTHONPATH": str(plugin_dir)}
    return subprocess.run(
        [sys.executable, "-m", "pytest", *TESTS_CIBLES.split(), "-k",
         MOTS_CLES, "-q", "--no-header", "-p", "no:cacheprovider", "-p",
         PLUGIN_NOM, "--tb=short"],
        cwd=str(racine), env=env, capture_output=True, text=True, timeout=300,
    )


def _bilan(proc: subprocess.CompletedProcess[str]) -> str:
    """La ligne de bilan pytest (« N passed, M failed ») ou un avis de banc."""
    for ligne in proc.stdout.splitlines():
        if "passed" in ligne or "failed" in ligne or "error" in ligne:
            return ligne.strip()
    return "aucune ligne de bilan (banc défectueux ?)"


def _verbeux(titre: str, proc: subprocess.CompletedProcess[str]) -> None:
    if os.environ.get("REPRO_VERBEUX"):
        print(f"\n--- {titre} (returncode={proc.returncode}) ---")
        print(proc.stdout[-4000:])
        if proc.stderr:
            print(proc.stderr[-2000:])


def _constats(racine: Path, travail: Path) -> list[str]:
    constats: list[str] = []

    # 1. IMAGE-BASH (structurel)
    texte = _lire(racine, "Dockerfile.test")
    if texte is None or not any(
        ligne.strip().startswith("RUN") and LIGNE_APK_TEST in ligne
        for ligne in texte.splitlines()
    ):
        constats.append(
            "IMAGE-BASH — Dockerfile.test n'installe pas bash (ligne "
            f"« {LIGNE_APK_TEST} » requise) : les tests qui exécutent les "
            "vraies étapes GitHub (bash -e) meurent sur l'image Alpine, qui "
            "n'embarque que busybox sh"
        )

    # 2. GARDE-EXECUTE (structurel)
    module_101 = _lire(racine, "tests/test_lot101_workflow_pipeline_env.py")
    if module_101 is None or GARDE_EXECUTE not in module_101:
        constats.append(
            "GARDE-EXECUTE — le helper _execute du lot 101 n'échoue pas "
            f"bruyamment sans bash (« {GARDE_EXECUTE} » absent) : l'absence "
            "de bash produit un FileNotFoundError muet sans remède nommé"
        )

    # 3. GARDE-DERIVE (structurel)
    garde_derive = any(
        GARDE_DERIVE in chemin.read_text(encoding="utf-8")
        for chemin in sorted((racine / "tests").glob("test_lot104_*.py"))
        if chemin.is_file()
    )
    if not garde_derive:
        constats.append(
            "GARDE-DERIVE — aucun test tests/test_lot104_*.py ne balaye les "
            "binaires subprocess de tests/*.py contre le contrat d'image : "
            "un nouveau test peut présupposer un binaire absent de l'image "
            "de test sans être vu (leçon lots 100/102/104)"
        )

    fournit = _contrat_fournit_bash(racine)

    # 4. EXEC-CONTRAT (réel — banc fidèle au contrat de l'arbre)
    proc = _pytest_cible(racine, _banc(travail / "contrat", avec_bash=fournit))
    _verbeux("EXEC-CONTRAT", proc)
    if proc.returncode != 0:
        detail = (
            "FileNotFoundError: 'bash' muet — le remède n'est nulle part"
            if not fournit and MUTUEL in proc.stdout
            else "échec inattendu (REPRO_VERBEUX=1 pour la sortie complète)"
        )
        constats.append(
            "EXEC-CONTRAT — pytest ciblé (12 tests : lot 101 + sonde lot "
            f"103) dans le banc fidèle au contrat de l'arbre (bash "
            f"{'fourni' if fournit else 'ABSENT'}) : {_bilan(proc)} — {detail}"
        )

    # 5. REMEDE-NOMME (réel — banc sans bash forcé)
    proc_force = _pytest_cible(racine, _banc(travail / "force", avec_bash=False))
    _verbeux("REMEDE-NOMME", proc_force)
    if proc_force.returncode != 0 and GARDE_EXECUTE not in proc_force.stdout:
        constats.append(
            "REMEDE-NOMME — sans bash, l'exécution échoue SANS nommer le "
            f"remède (« {GARDE_EXECUTE} » absent de la sortie pytest ; "
            f"{_bilan(proc_force)}) : FileNotFoundError silencieux au lieu "
            "d'un échec documenté qui indique le correctif"
        )

    return constats


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else (
        os.environ.get("REPRO_ROOT") or Path(__file__).resolve().parent.parent
    )
    racine = Path(arg).resolve()
    if not (racine / "tests" / "test_lot101_workflow_pipeline_env.py").is_file():
        print(f"arbre invalide (tests lot 101 introuvables) : {racine}",
              file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="repro104-image-") as tmp:
        constats = _constats(racine, Path(tmp))

    fournit = _contrat_fournit_bash(racine)
    print(f"arbre sondé : {racine}")
    print("contrat d'image : bash "
          f"{'FOURNI par Dockerfile.test' if fournit else 'ABSENT de Dockerfile.test'}")
    if constats:
        print(f"\n{len(constats)}/5 défauts prouvés :")
        for c in constats:
            print(f"  - {c}")
        print("\nattendu : 5/5 AVANT correctif (état lot 103, défauts 1+2), "
              "0/5 APRÈS — exit 1 tant qu'un défaut subsiste.")
        return 1
    print("\n0/5 défauts : l'image de test fournit bash (apk add make bash), "
          "la garde _execute échoue bruyamment en nommant le remède (pas de "
          "skip silencieux), la garde de dérive ferme la classe de défaut "
          "pour toute la suite, et les douze tests d'exécution (lot 101 + "
          "sonde lot 103) passent dans le banc fidèle au contrat.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
