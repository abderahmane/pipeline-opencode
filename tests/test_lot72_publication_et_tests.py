"""Tests du lot 72 — publication et tests : quatre écarts signalés par l'opérateur.

- T1 : un fichier de build AJOUTÉ (.mvn/maven.config, pom.xml, angular.json) est
  examiné comme une modification — un nouveau `.mvn/maven.config` portant
  `-DskipTests` était classé « code ordinaire » et passait la barrière (seule la
  modification d'un fichier existant était repérée) ;
- T2 : désactivations manquantes (assumeTrue(false)/assumeFalse(true) JUnit,
  `.skipIf` Bun/Vitest/Deno, `.skip.each` Jest) et FAUX POSITIF supprimé : le
  comptage des marqueurs porte sur le CODE SEUL — commentaires (//, /* */, #)
  ET contenus de chaînes effacés avant comptage (guillemets conservés) ; un
  simple commentaire contenant « it.only » ne bloque plus, et une donnée de
  test qui contient une forme (littéral dans une suite qui teste ces marqueurs)
  non plus ; un marqueur déplacé du code vers un commentaire est une
  réactivation, jamais une désactivation ;
- T3 : un message d'environnement imprimé par un TEST qui simule l'erreur
  (« ENOSPC », « npm ERR! network ») ne fait plus barrage — si le runner produit
  son verdict après la DERNIÈRE occurrence, l'échec final est un bug de code et
  l'auto-correction se lance (avant : 0 tentative) ; une panne réelle (message
  en fin de sortie, rien après) reste classée panne d'environnement ;
- T4 : `validate_branch_name` — un nom de branche commençant par « - » serait lu
  comme une OPTION par git (`git checkout --no-overwrite-ignore --detach` détache
  HEAD au lieu de basculer) ; refus fail-closed AVANT toute exécution aux entrées
  git_ops. Non exploitable avec les noms générés par le pipeline
  (feat_…/feat_resume_issueN) : durcissement défensif, oracle indépendant
  `git check-ref-format --branch` pour prouver l'absence de faux positif.

Vrais dépôts git pour les scénarios e2e (comme lots 40/60/61).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from opencode_pipeline.autocorrect_guard import config_change_detail, skip_marker_detail
from opencode_pipeline.config import Config
from opencode_pipeline.env_failure import (
    DISK_FULL,
    NPM_REGISTRY,
    classify_env_failure,
)
from opencode_pipeline.git_ops import (
    CmdResult,
    GitCommandError,
    branch_work_summary,
    commit_and_push,
    commits_beyond,
    create_or_checkout_branch,
    validate_branch_name,
    write_local_patch,
)
from opencode_pipeline.publish_gate import (
    CAT_CODE,
    CAT_TEST_CONFIG,
    classify_path,
    evaluate_publication,
)

# ---------------------------------------------------------------------------
# T1 — un fichier de build AJOUTÉ est examiné comme une modification
# ---------------------------------------------------------------------------

MAVEN_SKIP = "-DskipTests\n"
MAVEN_NEUTRE = "-Xmx2048m\n"


def test_maven_config_ajoute_avec_skiptests_est_config_test():
    # L'écart opérateur : avant le lot 72, statut A → config_change_detail jamais
    # appelé → catégorie « code » → publication autorisée.
    cat, detail = classify_path(".mvn/maven.config", "A", new_text=MAVEN_SKIP)
    assert cat == CAT_TEST_CONFIG
    assert "skipTests" in detail and "désactivation" in detail


def test_pom_xml_ajoute_avec_skiptests_est_config_test():
    cat, detail = classify_path("pom.xml", "A", new_text="<skipTests>true</skipTests>")
    assert cat == CAT_TEST_CONFIG
    assert "skipTests" in detail


def test_maven_config_ajoute_neutre_reste_code():
    # Sans drapeau de désactivation, un nouveau maven.config reste du code ordinaire
    # (le doute ne bloque pas : le contenu décide, comme vite.config.*).
    cat, _ = classify_path(".mvn/maven.config", "A", new_text=MAVEN_NEUTRE)
    assert cat == CAT_CODE


def test_maven_config_modifie_avec_skiptests_reste_bloque():
    # Non-régression : la modification d'un fichier existant était déjà repérée.
    cat, detail = classify_path(
        ".mvn/maven.config", "M", old_text=MAVEN_NEUTRE, new_text=MAVEN_NEUTRE + MAVEN_SKIP,
    )
    assert cat == CAT_TEST_CONFIG
    assert "skipTests" in detail


def test_angular_json_ajoute_le_verbe_ajoutee():
    new = '{"projects": {"app": {"architect": {"test": {"builder": "@angular/cli"}}}}}'
    detail = config_change_detail("angular.json", "", new)
    assert detail is not None and "ajoutée" in detail and "app" in detail


def test_angular_json_modifie_garde_le_verbe_modifiee():
    old = '{"projects": {"app": {"architect": {"test": {"builder": "a"}}}}}'
    new = '{"projects": {"app": {"architect": {"test": {"builder": "b"}}}}}'
    detail = config_change_detail("angular.json", old, new)
    assert detail is not None and "modifiée" in detail


def test_e2e_maven_config_ajoute_bloque_la_publication(tmp_path: Path):
    # Fil complet sur un VRAI dépôt : baseline → ajout de .mvn/maven.config avec
    # -DskipTests → la barrière refuse la publication en mode additions.
    repo = tmp_path / "repo-mvn"
    _git_init(repo)
    _write(repo, {"src/app.js": "console.log(1)\n"})
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    baseline = _tree(repo)
    _write(repo, {".mvn/maven.config": MAVEN_SKIP})
    _git(repo, "add", "-A")
    verdict = evaluate_publication(
        _cfg(tmp_path), repo, "repo-mvn", "feat_x", baseline, policy_active=True, tests_ok=True,
    )
    assert verdict.blocked
    assert any("maven.config" in r for r in verdict.reasons), verdict.reasons


# ---------------------------------------------------------------------------
# T2 — nouveaux marqueurs de désactivation + commentaires ignorés
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("new,famille", [
    ("test.skipIf(isWindows)(\"cas\", fn)", ".skipIf"),
    ("it.skipIf(process.env.CI)(\"cas\", fn)", ".skipIf"),
    ("describe.skipIf(lent)(\"suite\", () => {})", ".skipIf"),
    ("test.skip.each([[1], [2]])(\"cas %d\", n => {})", ".skip.each"),
    ("Assume.assumeTrue(false);", "assumeTrue(false)"),
    ("Assumptions.assumeFalse(true);", "assumeFalse(true)"),
])
def test_nouvelles_familles_detectees(new: str, famille: str):
    detail = skip_marker_detail("", new)
    assert detail is not None
    assert famille in detail and "désactivé" in detail


def test_assume_avec_condition_variable_ne_compte_pas():
    # Seules les formes INCONDITIONNELLES (assumeTrue(false)/assumeFalse(true))
    # désactivent le test ; une condition réelle reste un skip légitime.
    assert skip_marker_detail("", "Assume.assumeTrue(condition);") is None


def test_commentaire_it_only_ne_bloque_plus():
    # L'écart opérateur : un simple commentaire contenant « it.only » bloquait.
    new = "// FIXME: rétablir it.only après le correctif\nit(\"fonctionne\", () => {});"
    assert skip_marker_detail("", new) is None


@pytest.mark.parametrize("new", [
    "# on n'utilise pas test.skipIf ici, la suite tourne partout\nit(\"a\", fn);",
    "/* il.only? non: it.only est interdit par la charte */\nit(\"a\", fn);",
    "/*\nit.only\ntest.skip.each\n*/\nit(\"a\", fn);",
    "// only\n// skip\n// xit\nit(\"a\", fn);",
])
def test_commentaires_de_toutes_les_formes_ne_bloquent_plus(new: str):
    assert skip_marker_detail("", new) is None


def test_marqueur_reel_en_code_reste_detecte():
    detail = skip_marker_detail("", "it.only(\"seul\", fn);")
    assert detail is not None and "only" in detail


def test_chaine_respectee_marqueur_apres_url_compte():
    # Le // d'une URL de CHAÎNE ne doit pas effacer la fin de ligne :
    # un vrai it.only en CODE après la chaîne reste bloqué.
    new = 'const url = "https://example.com"; it.only("x", fn);'
    detail = skip_marker_detail("", new)
    assert detail is not None and "only" in detail


def test_donnees_de_test_avec_marqueur_ne_bloquent_plus():
    # Une suite qui TESTE ces marqueurs (littéraux dans ses données) ne doit pas
    # être bloquée : le contenu des chaînes est une donnée, jamais exécutable.
    # Preuve concrète : les propres fichiers de tests du lot 72 étaient bloqués.
    donnees = (
        'CAS = [("test.skipIf(isWindows)(\"cas\", fn)", ".skipIf"),\n'
        '       ("Assume.assumeTrue(false);", "JUnit"),\n'
        '       ("test.skip.each([[1]])(\"c\", f)", ".each")]\n'
        'def test_familles():\n'
        '    assert "assumeFalse(true)" in CAS\n'
    )
    assert skip_marker_detail("", donnees) is None


def test_marqueur_deplace_en_commentaire_est_une_reactivation():
    # Ancien : it.only en CODE (1). Nouveau : le même en COMMENTAIRE (0).
    # Le compte DESCEND : réactivation du reste de la suite, pas une désactivation.
    assert skip_marker_detail("it.only(\"x\", fn);", "// it.only(\"x\", fn);") is None


def test_marqueur_ajoute_en_code_apres_un_commentaire_bloque():
    old = "// note de revue\nit(\"a\", fn);"
    new = "// note de revue\nit.only(\"a\", fn);"
    assert skip_marker_detail(old, new) is not None


def test_docstring_ne_compte_plus():
    # Une docstring/chaîne est une donnée : un marqueur écrit dedans ne compte
    # plus (seul le CODE compte) — un littéral n'exécute rien sans eval.
    detail = skip_marker_detail('', '"""\nUtilise it.only(...) pour isoler.\n"""\n')
    assert detail is None


# ---------------------------------------------------------------------------
# T3 — un message d'environnement simulé par un test n'est pas une panne
# ---------------------------------------------------------------------------

ENOSPC_SIMULE = (
    "FAIL src/disk.test.js\n"
    "  ● gère une écriture en disque plein (ENOSPC)\n"
    "    expect(handleWriteError(err)).toBe('retry')\n"
    "    Received: 'crash'\n"
    "\n"
    "Test Suites: 1 failed, 1 total\n"
    "Tests:       1 failed, 5 passed, 6 total\n"
    "Time:        2.014 s\n"
)

NPM_NETWORK_SIMULE = (
    "> serve\n"
    "journal de l'application : npm ERR! network (simulé par le test)\n"
    "  2 passing (30ms)\n"
    "  1 failing\n"
    "  1 pending\n"
)


def test_enospc_simule_par_un_test_n_est_pas_une_panne():
    env = classify_env_failure(CmdResult(1, ENOSPC_SIMULE, ""))
    assert env is None   # avant le lot 72 : DISK_FULL, 0 tentative d'auto-correction


def test_npm_network_simule_n_est_pas_une_panne():
    env = classify_env_failure(CmdResult(1, NPM_NETWORK_SIMULE, ""))
    assert env is None


@pytest.mark.parametrize("verdict", [
    "Tests: 1 failed, 5 passed, 6 total\n",          # jest
    " Test Files  1 failed (1)\n      Tests  1 failed (2)\n",   # vitest
    "  2 passing (30ms)\n  1 failing\n",              # mocha
    "=========== short test summary info ============\n",  # pytest
    "================= 1 failed, 2 passed in 0.53s =================\n",  # pytest
])
def test_verdicts_de_tous_les_runners_desserrant_la_famille(verdict: str):
    sortie = "le test vérifie la gestion de ENOSPC\n" + verdict + "npm ERR! code EAI_AGAIN simulé\n"
    assert classify_env_failure(CmdResult(1, sortie, "")) is None


def test_disque_reellement_plein_reste_une_panne():
    # Non-régression : message bloquant en FIN de sortie (rien après) → panne.
    env = classify_env_failure(CmdResult(1, "npm error code ENOSPC\nnpm error write — No space left on device", ""))
    assert env is not None and env.kind == DISK_FULL


def test_reseau_reellement_bloquant_reste_une_panne():
    env = classify_env_failure(CmdResult(1, "", "npm error code ECONNREFUSED\nnpm error registry.npmjs.org"))
    assert env is not None and env.kind == NPM_REGISTRY


def test_derniere_occurrence_fait_foi():
    # ENOSPC simulé au milieu (verdict ensuite) MAIS panne réelle à la fin :
    # la DERNIÈRE occurrence n'est suivie d'aucun verdict → panne retenue.
    sortie = ENOSPC_SIMULE + "write failed: No space left on device\n"
    env = classify_env_failure(CmdResult(1, sortie, ""))
    assert env is not None and env.kind == DISK_FULL


def test_famille_desserrsie_n_masque_pas_une_autre_panne():
    # ENOSPC simulé (ignoré) + navigateur indisponible RÉEL en fin : la famille
    # navigateur, elle, n'est pas desserrée — la panne est reconnue.
    sortie = ENOSPC_SIMULE + "Error: Failed to launch the browser process!\n"
    env = classify_env_failure(CmdResult(1, sortie, ""))
    assert env is not None and "navigateur" in env.reason


def test_autocorrect_se_lance_sur_enospc_simule(config, tmp_path, node_repo, monkeypatch):
    # Intégration (harnais lot 37) : la sortie avec ENOSPC simulé + verdict jest
    # doit déclencher l'IA de correction — plus jamais « 0 tentative ».
    config.test_fix_max_attempts = 3
    config.test_fix_max_total_sec = 600
    config.timeout_test_sec = 60
    config.timeout_dev_sec = 60
    appels = {"fix": 0, "tests": 0}

    def fake_run_tests(*a, **k):
        appels["tests"] += 1
        if appels["tests"] == 1:
            return CmdResult(1, ENOSPC_SIMULE, "")
        return CmdResult(0, "tests ok", "")

    def fake_fix(*a, **k):
        appels["fix"] += 1
        return 0, "corrigé"

    monkeypatch.setattr("opencode_pipeline.pipeline.run_tests", fake_run_tests)
    monkeypatch.setattr("opencode_pipeline.pipeline._run_task_guarded", fake_fix)
    from opencode_pipeline.pipeline import _test_with_autocorrect
    out = _test_with_autocorrect(config, "todo-backend", node_repo, "node")
    assert out.attempts == 1 and out.env_failure is None
    assert appels["fix"] == 1


# ---------------------------------------------------------------------------
# T4 — noms de branche option-like refusés avant toute exécution git
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("invalide", [
    "--detach", "-b", "-x", "a b", "a\tb", "a\nb", "", "a..b", "x@{y", "@",
    "/absolu", "relatif/", "point.", "ref.lock", "a//b", "a/.caché",
    "tilde~1", "caret^", "colon:x", "star*x", "quest?x", "brack[x", "back\\x",
])
def test_validate_branch_name_refuse_les_noms_dangereux(invalide: str):
    with pytest.raises(GitCommandError):
        validate_branch_name(invalide)


@pytest.mark.parametrize("valide", [
    "main", "master", "feat_x", "feat_resume_issue43", "feat_slug_2610181234_ab12cd34",
    "release/2.0", "v1.0.1", "hotfix/2024-01-15", "ok.name", "sujet@mais-pas-seul",
])
def test_validate_branch_name_accepte_tout_nom_git_valide(valide: str):
    assert validate_branch_name(valide) == valide


@pytest.mark.parametrize("valide", [
    "main", "feat_resume_issue43", "feat_slug_2610181234_ab12cd34",
    "release/2.0", "v1.0.1", "hotfix/2024-01-15",
])
def test_pas_de_faux_positif_contre_l_oracle_git(valide: str, tmp_path: Path):
    # Oracle indépendant : git lui-même accepte chaque nom que le validateur accepte.
    resultat = subprocess.run(
        ["git", "check-ref-format", "--branch", valide],
        cwd=tmp_path, capture_output=True,
    )
    assert resultat.returncode == 0, valide


def test_nommes_generes_par_le_pipeline_passent():
    from opencode_pipeline.opencode_runner import (
        generate_local_branch_name,
        resume_branch_name,
    )
    for nom in (generate_local_branch_name("corrige le calcul de tva"), resume_branch_name(43)):
        validate_branch_name(nom)   # ne lève pas


def test_create_or_checkout_refuse_nom_option_like_sans_executer_git(tmp_path: Path, monkeypatch):
    appels: list[list[str]] = []

    def espion(cmd, *a, **k):
        appels.append(cmd)
        return CmdResult(1, "", "ne doit pas être appelé")

    monkeypatch.setattr("opencode_pipeline.git_ops.run", espion)
    resultat = create_or_checkout_branch(tmp_path / "repo", "--detach", "ns", "repo", "token")
    assert not resultat.ok and "option" in resultat.stderr
    assert appels == []   # aucun git exécuté : refus AVANT toute commande


def test_create_or_checkout_refuse_base_option_like(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("opencode_pipeline.git_ops.run",
                        lambda cmd, *a, **k: CmdResult(1, "", "ne doit pas être appelé"))
    resultat = create_or_checkout_branch(tmp_path / "repo", "feat_x", "ns", "repo", "token", base_branch="-b")
    assert not resultat.ok and "invalide" in resultat.stderr


def test_commits_beyond_nom_invalide_renvoie_none_sans_git(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("opencode_pipeline.git_ops.run",
                        lambda cmd, *a, **k: pytest.fail("git ne doit pas être exécuté"))
    assert commits_beyond(tmp_path, "main", "--detach") is None


def test_branch_work_summary_nom_invalide_renvoie_none(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("opencode_pipeline.git_ops.run",
                        lambda cmd, *a, **k: pytest.fail("git ne doit pas être exécuté"))
    assert branch_work_summary(tmp_path, "main", "--detach") is None


def test_commit_and_push_refuse_nom_invalide_avant_staging(tmp_path: Path, monkeypatch):
    def pas_de_staging(*a, **k):
        pytest.fail("le staging ne doit pas être tenté sur un nom invalide")

    monkeypatch.setattr("opencode_pipeline.git_ops.stage_changes", pas_de_staging)
    resultat = commit_and_push(tmp_path, "--detach", "msg", "ns", "repo", "token")
    assert not resultat.ok and "option" in resultat.stderr


def test_write_local_patch_nom_invalide_leve_avant_git(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("opencode_pipeline.git_ops.run",
                        lambda cmd, *a, **k: pytest.fail("git ne doit pas être exécuté"))
    with pytest.raises(GitCommandError):
        write_local_patch(tmp_path, "--detach", "main")


# ---------------------------------------------------------------------------
# Harnais (même style que les lots 40/61)
# ---------------------------------------------------------------------------

def _git(path: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    return path


def _tree(repo: Path) -> str:
    return subprocess.run(["git", "write-tree"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def node_repo(tmp_path):
    repo = tmp_path / "repo-node"
    repo.mkdir()
    return repo


def _cfg(tmp_path: Path) -> Config:
    (tmp_path / "data").mkdir(exist_ok=True)
    return Config(
        repos=[],
        data_dir=tmp_path / "data",
        gitlab_token="fake", telegram_bot_token="fake", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=False,
    )
