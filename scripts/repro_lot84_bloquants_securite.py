#!/usr/bin/env python3
"""Reproduction des CINQ bloquants sécurité corrigés par le lot 84.

Chaque constat retourne True = DÉFAUT PRÉSENT (comportement d'avant lot 84),
False = corrigé. Bilan attendu : 5/5 sur un arbre d'avant lot 84 (prev_lot84),
0/5 sur l'état lot 84. Arbre cible : le dépôt contenant ce script, ou l'argument
1, ou la surcharge d'environnement REPO_LOT84 (même convention que lot 83).

Constats et méthode :
1. `.npmrc` classée « code ordinaire » → `classify_path(".npmrc", "A")` ne
   retourne PAS config_test : `script-shell=/bin/true` peut partir publié et
   faire réussir `npm test` sans rien lancer.
2. le push envoie le NOM de branche → dépôt réel + remote nu local + un
   « processus survivant » injecté après l'update-ref (commit par-dessus la
   branche) : le push publie-t-il autre chose que le SHA vérifié ?
3. les secrets de l'historique ne sont pas scannés → dépôt réel où un secret
   est ajouté puis supprimé (invisible du diff net comme de l'index) : le
   module extrait-il les blobs de chaque commit de la plage base..HEAD ?
4. 4 générations de nettoyage, cgroup facultatif → `_ESCAPE_ROUNDS` vaut
   encore 4, ou `run_in_process_group` n'a pas de paramètre require_cgroup
   (les 8 générations reproduites laissaient 4 survivants).
5. la baseline d'une reprise est la photo post-réutilisation → la branche ne
   connaît pas `merge_base_tree` ou le pipeline ne classe pas le diff depuis
   le point de départ (le `.gitlab-ci.yml` commité avant interruption
   échappait au classement alors qu'il part dans la MR).

Les constats 2 et 3 créent leurs dépôts dans un dossier temporaire (git
configuré localement, push réel vers un remote nu) — aucune ressource externe.
"""
from __future__ import annotations

import inspect
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _arbre() -> Path:
    if len(sys.argv) > 1:
        arbre = Path(sys.argv[1]).resolve()
    elif os.environ.get("REPO_LOT84"):
        arbre = Path(os.environ["REPO_LOT84"]).resolve()
    else:
        arbre = Path(__file__).resolve().parent.parent   # scripts/ → dépôt
        if not (arbre / "opencode_pipeline" / "git_ops.py").is_file():
            # script hors dépôt (atelier) : arbre de travail merged par défaut
            arbre = arbre / "build_user_zip" / "merged"
    if not (arbre / "opencode_pipeline" / "git_ops.py").is_file():
        raise SystemExit(f"arbre cible invalide (opencode_pipeline introuvable) : {arbre}")
    return arbre


ARBRE = _arbre()
sys.path.insert(0, str(ARBRE))

from opencode_pipeline import (  # noqa: E402
    git_ops,
    pipeline,
    procgroup,
    publish_gate,  # noqa: E402
)
from opencode_pipeline import secret_scan as ss  # noqa: E402


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args} : {result.stderr}"
    return result.stdout.strip()


def _depot_avec_remote(racine: Path) -> tuple[Path, Path]:
    depot = racine / "depot"
    depot.mkdir()
    _git(depot, "init", "-q", "-b", "main")
    _git(depot, "config", "user.email", "repro@example.com")
    _git(depot, "config", "user.name", "Repro")
    (depot / "README.md").write_text("initial\n")
    _git(depot, "add", "-A")
    _git(depot, "commit", "-q", "-m", "initial")
    nu = racine / "nu.git"
    nu.mkdir()
    _git(nu, "init", "-q", "--bare")
    _git(depot, "remote", "add", "origine", str(nu))
    _git(depot, "push", "-q", "origine", "main")
    _git(depot, "checkout", "-q", "-b", "travail")
    return depot, nu


def constat_1_npmrc_classee_code() -> bool:
    categorie, _ = publish_gate.classify_path(".npmrc", "A")
    return categorie != "config_test"


def constat_2_push_du_nom_et_non_du_sha() -> bool:
    depot, nu = _depot_avec_remote(Path(tempfile.mkdtemp(prefix="repro84-push-")))
    vrai_run, vrai_remote_url = git_ops.run, git_ops._remote_url
    git_ops._remote_url = lambda ns, r, u="": str(nu)
    vus: dict[str, str] = {}
    try:
        def run_avec_stray(cmd, **kwargs):
            resultat = vrai_run(cmd, **kwargs)
            if cmd[:2] == ["git", "update-ref"] and len(cmd) >= 7 and cmd[4] == "refs/heads/travail":
                # le commit vient d'être posé (cmd[5]) : c'est LUI le SHA vérifié.
                vus["verifie"] = cmd[5]
                # le « processus survivant » avance la branche entre commit et push
                arbre = _git(depot, "rev-parse", f"{cmd[5]}^{{tree}}")
                stray = _git(depot, "commit-tree", arbre, "-p", cmd[6], "-m", "stray jamais testé")
                _git(depot, "update-ref", "refs/heads/travail", stray, cmd[5])
            return resultat

        git_ops.run = run_avec_stray   # type: ignore[assignment]
        (depot / "f.txt").write_text("travail légitime\n")
        _git(depot, "add", "-A")
        resultat = git_ops.commit_and_push(depot, "travail", "travail légitime", "ns", "repo", "tok")
        sha_verifie = vus.get("verifie", "")
        if not resultat.ok or not sha_verifie:
            return True   # le push n'a même pas abouti : scénario dégradé = défaut
        remote_tip = _git(nu, "rev-parse", "travail")
        stray = _git(depot, "rev-parse", "travail")
        assert stray != sha_verifie, "le stray n'a pas pu être posé : repro invalide"
        # DÉFAUT : le serveur a reçu AUTRE CHOSE que le SHA vérifié (le commit du survivant).
        return remote_tip != sha_verifie
    finally:
        git_ops.run, git_ops._remote_url = vrai_run, vrai_remote_url


def constat_3_historique_non_scanne() -> bool:
    if not hasattr(ss, "extract_historique_blobs"):
        return True   # aucun balayage d'historique : le secret intermédiaire part sans scan
    depot = Path(tempfile.mkdtemp(prefix="repro84-histo-")) / "depot"
    depot.mkdir()
    _git(depot, "init", "-q", "-b", "main")
    _git(depot, "config", "user.email", "repro@example.com")
    _git(depot, "config", "user.name", "Repro")
    (depot / "README.md").write_text("initial\n")
    _git(depot, "add", "-A")
    _git(depot, "commit", "-q", "-m", "initial")
    _git(depot, "checkout", "-q", "-b", "travail")
    (depot / "identite.txt").write_text("jeton = SUPERSECRET-REPRO-84\n")
    _git(depot, "add", "-A")
    _git(depot, "commit", "-q", "-m", "ajout du secret")
    (depot / "identite.txt").unlink()
    _git(depot, "add", "-A")
    _git(depot, "commit", "-q", "-m", "retrait du secret")
    assert _git(depot, "diff", "--name-only", "main...travail") == ""   # invisible du diff net
    dest = Path(tempfile.mkdtemp(prefix="repro84-extract-"))
    # Lot 86 : l'extraction écrit des NOMS NEUTRES (b00001…) — le secret se lit
    # dans le contenu extrait, plus jamais à son chemin d'origine.
    mapping: dict[str, str] = {}
    try:
        sautes, erreur = ss.extract_historique_blobs(depot, "main", dest, mapping)
    except TypeError:
        # arbre d'AVANT le lot 86 : ancienne signature (chemin d'origine conservé) —
        # le jugement porte alors sur la seule question du lot 84 : le secret est-il
        # bien extrait (donc scanné) ?
        sautes, erreur = ss.extract_historique_blobs(depot, "main", dest)
        return not (erreur is None and (dest / "identite.txt").is_file())
    if erreur is not None:
        return False   # échec fermé : le défaut de passage silencieux est corrigé
    contenus = "".join(p.read_text(errors="replace") for p in dest.rglob("*") if p.is_file())
    if "SUPERSECRET-REPRO-84" not in contenus:
        return True    # le secret du net n'est PAS dans l'extraction : scan aveugle
    return mapping.get("b00001") != "identite.txt"   # le lien vers le vrai chemin manque


def constat_4_survivants_et_cgroup_facultatif() -> bool:
    source = inspect.getsource(procgroup)
    if "_ESCAPE_ROUNDS = 4" in source:
        return True   # 8 générations fork/setsid → 4 survivants (reproduit)
    if "require_cgroup" not in inspect.signature(procgroup.run_in_process_group).parameters:
        return True   # le confinement cgroup reste facultatif pour l'agent
    return False


def constat_5_baseline_apres_reutilisation() -> bool:
    if not hasattr(git_ops, "merge_base_tree"):
        return True   # le point de départ de branche n'est même pas calculable
    source = inspect.getsource(pipeline)
    if "_baselines_publication" not in source:
        return True   # la baseline reste la photo post-réutilisation (angle mort d'origine)
    return False


CONSTATS = [
    ("B1 .npmrc classée code (script-shell peut neutraliser les tests)", constat_1_npmrc_classee_code),
    ("B2 push du NOM de branche (le survivant est publié)", constat_2_push_du_nom_et_non_du_sha),
    ("B3 secret de l'historique non scanné", constat_3_historique_non_scanne),
    ("B4 nettoyage 4 générations + cgroup facultatif", constat_4_survivants_et_cgroup_facultatif),
    ("B5 baseline de reprise = photo post-réutilisation", constat_5_baseline_apres_reutilisation),
]


def main() -> int:
    defauts = 0
    for titre, constat in CONSTATS:
        present = constat()
        defauts += bool(present)
        print(f"[{'DÉFAUT' if present else '  OK  '}] {titre}")
    print(f"\nBilan : {defauts}/{len(CONSTATS)} défaut(s) présent(s) sur {ARBRE}")
    print("Attendu : 5/5 sur un arbre d'avant lot 84, 0/5 sur l'état lot 84.")
    return 0 if defauts in (0, len(CONSTATS)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
