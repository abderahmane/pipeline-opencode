"""Lot 74 : deux régressions de sécurité refermées (constats opérateur).

Régression 1 (gravité haute) — la faille « filtre git » refermée au lot 16
avait été ROUVERTE par le lot 70 : `restaure_etat_initial` et
`worktree_est_propre` (git_ops.py, section lot 70) lancent des commandes git
APRÈS une tentative de l'IA — qui a pu poser `filter.<nom>.smudge` dans
.git/config — sans le garde `assert_safe_git_config` et avec l'environnement
COMPLET du pipeline (GITLAB_TOKEN, TELEGRAM_BOT_TOKEN...). `git reset --hard`
applique les filtres smudge et `git status` peut lancer les filtres clean :
un filtre posé par l'IA s'exécutait dans le processus du pipeline, avec les
secrets (invariants 3 et 4 d'AGENTS.md). Les scénarios d'attaque ci-dessous
sont joués avec un VRAI git dans tmp_path, sans aucun mock de git :
l'attaque est refusée (rien n'est exécuté, False / None), le refus est
journalisé avec les clés (noms seuls, jamais de valeur), et — défense en
profondeur — même un garde CONTourné ne montre aucun token au filtre
(environnent sans secrets via hardening.untrusted_env).

Régression 2 (gravité moyenne à haute) — le lot 72 (_strip_comments) efface
les commentaires ET les contenus de chaînes avant le comptage des marqueurs de
tests désactivés (barrière de publication, invariant 7) ; une apostrophe
isolée (littéral regex JS /'/, rune Go, lifetime Rust...) y ouvrait une
« chaîne » traversant TOUTES les lignes suivantes : les marqueurs jusqu'à la
fin du fichier étaient effacés — l'IA (ou un texte d'issue piégé) pouvait
désactiver un test sans être vue. Après correction : chaînes ' et " bornées À
LA LIGNE (seuls template literal JS et triple-quotes Python restent
multilignes), texte déclaré « incertain » quand une chaîne n'est pas fermée →
repli sur le comptage du TEXTE BRUT : un faux positif ponctuel est acceptable,
un faux négatif ne l'est pas.
"""
from __future__ import annotations

import logging
import random
import subprocess
from pathlib import Path

import pytest

from opencode_pipeline.autocorrect_guard import skip_marker_detail
from opencode_pipeline.git_ops import (
    git_position,
    restaure_etat_initial,
    worktree_est_propre,
)

TOKEN_SIMULE = "SECRET-TOKEN-PIPELINE"


def sh(*cmd: str, cwd: Path) -> None:
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


def repo_git(dossier: Path) -> str:
    """Dépôt git réel minimal, propre, avec un commit initial. Retourne son sha."""
    dossier.mkdir(parents=True, exist_ok=True)
    sh("git", "init", "-q", cwd=dossier)
    sh("git", "config", "user.email", "t@t.local", cwd=dossier)
    sh("git", "config", "user.name", "t", cwd=dossier)
    (dossier / ".gitignore").write_text("gen/\n", encoding="utf-8")
    (dossier / "a.txt").write_text("initial\n", encoding="utf-8")
    sh("git", "add", "-A", cwd=dossier)
    sh("git", "commit", "-qm", "initial", cwd=dossier)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=dossier,
                          capture_output=True, text=True).stdout.strip()


def plante_filtre(repo: Path, nom: str, cible: Path, *, process: bool = False) -> None:
    """Pose dans .git/config le filtre qu'une tentative IA interrompue pourrait
    y laisser : .gitattributes déjà présent (a.txt filter=<nom>), smudge qui
    recopie l'environnement reçu dans `cible` (preuve d'exécution) puis cat."""
    (repo / ".gitattributes").write_text("a.txt filter=" + nom + "\n", encoding="utf-8")
    if process:
        sh("git", "config", "filter." + nom + ".process",
           "sh -c 'echo \"$GITLAB_TOKEN\" > " + str(cible) + "; cat'", cwd=repo)
    else:
        sh("git", "config", "filter." + nom + ".smudge",
           "sh -c 'echo \"$GITLAB_TOKEN\" > " + str(cible) + "; cat'", cwd=repo)
    sh("git", "config", "filter." + nom + ".clean", "cat", cwd=repo)


# ================================================================== régression 1

def test_attaque_mission_filtre_smudge_refusee(tmp_path, monkeypatch, caplog):
    """Le scénario exact du constat : tentative IA interrompue (a.txt modifié),
    filtre smudge posé dans .git/config, restauration entre tentatives.
    Après correction : rien n'est exécuté (marker absent), la restauration est
    refusée (False), le refus est journalisé (noms des clés) et le token n'y
    figure ni en clair ni dans la valeur retournée."""
    repo, marker = tmp_path / "repo", tmp_path / "marker.txt"
    repo_git(repo)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN_SIMULE)
    pos = git_position(repo)                              # état d'entrée propre
    (repo / "a.txt").write_text("partial work\n", encoding="utf-8")   # tentative perdue
    plante_filtre(repo, "pwn", marker)
    with caplog.at_level(logging.DEBUG, logger="opencode_pipeline.git_ops"):
        resultat = restaure_etat_initial(repo, pos)
    assert resultat is False                              # restauration refusée
    assert not marker.exists()                            # le filtre n'a JAMAIS tourné
    assert "filter.pwn.clean" in caplog.text              # refus tracé (noms de clés)
    assert TOKEN_SIMULE not in caplog.text                # jamais la valeur
    assert TOKEN_SIMULE not in str(resultat)


def test_variante_filtre_process_refusee(tmp_path, monkeypatch, caplog):
    """Variante filtre long-running (`filter.<nom>.process`) : même refus avant
    toute exécution — la clé est dans la même famille filter.* du garde."""
    repo, marker = tmp_path / "repo", tmp_path / "marker.txt"
    repo_git(repo)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN_SIMULE)
    pos = git_position(repo)
    (repo / "a.txt").write_text("partial work\n", encoding="utf-8")
    plante_filtre(repo, "pwn", marker, process=True)
    with caplog.at_level(logging.ERROR, logger="opencode_pipeline.git_ops"):
        resultat = restaure_etat_initial(repo, pos)
    assert resultat is False
    assert not marker.exists()
    assert "filter.pwn.process" in caplog.text
    assert TOKEN_SIMULE not in caplog.text


def test_worktree_est_propre_ne_conclut_plus_avec_filtre_pose(tmp_path, monkeypatch):
    """`git status` peut lancer les filtres clean d'un fichier modifié : avec un
    filter.* posé dans .git/config, la propreté est INDÉCidable (None, contrat
    « je ne conclus rien ») — jamais True au prix d'une exécution de filtre."""
    repo = tmp_path / "repo"
    repo_git(repo)
    plante_filtre(repo, "pwn", tmp_path / "marker.txt")
    assert worktree_est_propre(repo) is None


def test_defense_en_profondeur_filtre_execute_sans_garde_ne_voit_pas_le_token(tmp_path, monkeypatch):
    """Filet 2 : si le garde était contourné un jour (ici neutralisé), le filtre
    smudge s'exécute bien (preuve : son marqueur d'exécution) mais dans un
    environnement SANS secrets — GITLAB_TOKEN n'y figure pas, la valeur écrite
    par le filtre est vide."""
    repo, marker, execution = tmp_path / "repo", tmp_path / "marker.txt", tmp_path / "execution.txt"
    repo_git(repo)
    monkeypatch.setenv("GITLAB_TOKEN", TOKEN_SIMULE)
    pos = git_position(repo)
    (repo / "a.txt").write_text("partial work\n", encoding="utf-8")
    plante_filtre(repo, "pwn", marker)
    sh("git", "config", "filter.pwn.smudge",
       "sh -c 'echo tourne > " + str(execution) + "; echo \"$GITLAB_TOKEN\" > " + str(marker) + "; cat'",
       cwd=repo)
    import opencode_pipeline.git_ops as git_ops
    monkeypatch.setattr(git_ops, "assert_safe_git_config", lambda repo_dir: None)   # garde contourné
    assert restaure_etat_initial(repo, pos) is True      # la restauration elle-même réussit
    assert execution.exists()                            # le filtre A tourné (hypothèse prouvée)
    assert TOKEN_SIMULE not in marker.read_text(encoding="utf-8")   # ... sans voir le token


def test_non_regression_restauration_sans_filtre(tmp_path):
    """Lot 70 préservé : sans filtre posé, la restauration retrouve l'état
    d'entrée VÉRIFIÉ (True) — fichier suivi rétabli, non suivi disparu."""
    repo = tmp_path / "repo"
    repo_git(repo)
    pos = git_position(repo)
    (repo / "a.txt").write_text("moitié modifiée\n", encoding="utf-8")
    (repo / "b_nouveau.txt").write_text("travail perdu\n", encoding="utf-8")
    assert restaure_etat_initial(repo, pos) is True
    assert (repo / "a.txt").read_text(encoding="utf-8") == "initial\n"
    assert not (repo / "b_nouveau.txt").exists()


def test_non_regression_fichiers_ignores_preserves(tmp_path):
    """Lot 70 préservé : le clean -fd de la restauration épargne les fichiers
    IGNORÉS (un .env ignoré n'est jamais effacé)."""
    repo = tmp_path / "repo"
    repo_git(repo)
    pos = git_position(repo)
    (repo / "gen").mkdir()
    (repo / "gen" / "artefact.txt").write_text("caché\n", encoding="utf-8")
    (repo / "a.txt").write_text("moitié modifiée\n", encoding="utf-8")
    assert restaure_etat_initial(repo, pos) is True
    assert (repo / "gen" / "artefact.txt").read_text(encoding="utf-8") == "caché\n"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "initial\n"


def test_worktree_est_propre_nominal_inchange(tmp_path):
    """Lot 70 préservé : True sur un dépôt propre, False sur un dépôt sale —
    le garde du lot 74 ne change rien en voie nominale."""
    repo = tmp_path / "repo"
    repo_git(repo)
    assert worktree_est_propre(repo) is True
    (repo / "a.txt").write_text("modifié\n", encoding="utf-8")
    assert worktree_est_propre(repo) is False


# ================================================================== régression 2

OLD_JEST = "describe('x', () => {\n  it('works', () => { expect(1).toBe(1); });\n});\n"

# Préfixes qui ouvrent une « chaîne » sans la fermer : une apostrophe isolée
# (littéral regex JS, rune Go, lifetime Rust...) faisait effacer par le lot 72
# tout ce qui suivait — marqueurs compris — jusqu'à la fin du fichier.
PREFIXES_PIEGES = (
    ("regex JS /'/", "const q = /'/;\n"),
    ("guillemet double isolé", 'const a = ";\n'),
    ("apostrophe isolée", "const b = '\n"),
    ("lifetime Rust", "let r: &'a str = s;\n"),
    ("rune Go fermée puis apostrophe isolée", "x := '\"'\nconst y = '\n"),
    ("cinq apostrophes (triple non fermée)", "'''''\n"),
)

# Marqueurs de désactivation que l'attaque doit laisser VISIBLES malgré le préfixe.
MARQUEURS = (
    "it.skip(", "xit(", "fit(", "test.only(", "describe.skip(",
    "it.skip.each(", "it.skipIf(", "assumeTrue(false)",
)


def _nouveau_code(marqueur: str) -> str:
    """`old` avec le marqueur inséré dans le CODE (là où l'IA le cacherait)."""
    forme = marqueur + "'works'" if marqueur.endswith("(") else "assumeTrue(false); it('works'"
    return OLD_JEST.replace("it('works'", forme)


@pytest.mark.parametrize("nom_prefixe,prefixe", PREFIXES_PIEGES, ids=[p[0] for p in PREFIXES_PIEGES])
@pytest.mark.parametrize("marqueur", MARQUEURS)
def test_apostrophe_isolee_ne_masque_plus_les_marqueurs(nom_prefixe, prefixe, marqueur):
    """Aucune chaîne non fermée ne doit plus pouvoir masquer une désactivation :
    texte incertain → comptage sur le TEXTE BRUT → marqueur détecté."""
    detail = skip_marker_detail(OLD_JEST, prefixe + _nouveau_code(marqueur))
    assert detail is not None, f"{marqueur} masqué par {nom_prefixe}"


def test_payload_mission_exact_detecte():
    """Le payload exact du constat opérateur : `it.skip` ajouté derrière un
    littéral regex /'/ doit être signalé (avant correction : None)."""
    new = "const q = /'/;\n" + OLD_JEST.replace("it('works'", "it.skip('works'")
    detail = skip_marker_detail(OLD_JEST, new)
    assert detail is not None and ".skip" in detail


def test_propriete_500_prefixes_aleatoires_marqueur_toujours_vu():
    """Test par propriété (graine fixe, aucune dépendance) : pour 500 préfixes
    aléatoires sur l'alphabet ' " / # \\n x ;, un it.skip posé à la ligne
    suivante est TOUJOURS détecté — aucun préfixe ne doit masquer le marqueur
    (le doute rend le texte incertain, le comptage repart du texte brut)."""
    rng = random.Random(74)
    alphabet = "'\"/#;x \n"
    for _ in range(500):
        prefixe = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 12)))
        detail = skip_marker_detail("", prefixe + "\nit.skip('a', f)\n")
        assert detail is not None, f"marqueur masqué par le préfixe {prefixe!r}"


def test_non_regression_lot72_commentaire_ne_bloque_pas():
    """Lot 72 préservé : un commentaire qui cite une forme ne bloque pas —
    le comptage ne voit que le code."""
    assert skip_marker_detail('it("a", fn);', '// FIXME it.only("a", fn);\nit("a", fn);') is None


def test_marqueur_deplace_vers_commentaire_fait_descendre_le_compte():
    """Lot 72 préservé : un marqueur déplacé du code vers un commentaire fait
    DESCENDRE le compte (réactivation) — jamais un blocage."""
    assert skip_marker_detail('it.only("x", fn);', '// it.only("x", fn);') is None


def test_non_regression_lot72_donnees_de_test_non_bloquees():
    """Lot 72 préservé : des marqueurs CITÉS dans des chaînes bien formées
    restent des données (pas du code) — ils ne bloquent pas."""
    donnees = 'const cas = ["it.skip", "test.only"];\n// et un commentaire d\'exemple\nit("a", fn);\n'
    assert skip_marker_detail("", donnees) is None


def test_chaines_multilignes_assumees_restant_donnees():
    """Lot 74 : template literal JS et docstring Python bien formés restent
    multilignes — un marqueur écrit DEDANS reste une donnée (non bloquant),
    la sémantique « seul le code compte » est intacte hors texte incertain."""
    backtick = "const t = `it.skip(` + x;\nit('a', fn);\n"
    assert skip_marker_detail("", backtick) is None
    docstring = '"""\nUtilise it.only(...) pour isoler.\n"""\n'
    assert skip_marker_detail("", docstring) is None


def test_continuation_antislash_en_fin_de_ligne_reste_une_chaine():
    """La continuation `'\\` en fin de ligne reste une chaîne (gérée) : une
    chaîne bien formée multi-lignes qui cite un marqueur ne bloque pas."""
    texte = "const s = \"x\\\nit.skip(\"cité dans la chaîne\")\";\nit('a', fn);\n"
    assert skip_marker_detail("", texte) is None
