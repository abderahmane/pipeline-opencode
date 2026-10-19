"""Tests du lot 40 — contrôle de l'intégrité des tests et du code publié.

Deux barrières avant push (opencode_pipeline.publish_gate) :
1. politique de contenu : le diff publié est classé (tests, config de test, scripts de
   validation, CI, dépendances, sensible) et bloque par défaut (mode additions depuis le
   lot 60 : seuls les ajouts purs dans un fichier de test existant sont signalés) ;
2. empreinte du contenu : l'arbre indexé après les tests est revérifié dans
   commit_and_push — toute mutation entre validation et publication est refusée.

Vrais dépôts git locaux (comme test_git_ops.py / test_autocorrect_guard.py) : ce sont
les comportements réels de `git write-tree` et `git diff --raw` qui sont vérifiés.
Les scénarios couvrent la consigne du lot : modification/suppression/désactivation de
tests, scripts de validation, CI, code normal, dérive entre tests et push, fichiers
supprimés/renommés/ajoutés, liens symboliques et chemins inhabituels, exceptions
autorisées et refusées, échec de contrôle de sécurité, erreur d'empreinte, et le
contournement par la config (l'agent ne peut pas modifier la politique depuis le repo).
"""
from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

import pytest

from opencode_pipeline import git_ops
from opencode_pipeline.autocorrect_guard import snapshot_tree
from opencode_pipeline.config_check import check_publication_policy
from opencode_pipeline.git_ops import CmdResult, PublicationMismatch, commit_and_push
from opencode_pipeline.publish_gate import (
    CAT_CI,
    CAT_CODE,
    CAT_DEPENDENCY,
    CAT_SENSITIVE,
    CAT_TEST,
    CAT_TEST_CONFIG,
    CAT_UNUSUAL,
    CAT_VALIDATION,
    DiffEntry,
    classify_path,
    evaluate_policy,
    evaluate_publication,
    staged_tree,
    unusual_path_reason,
)

OK = CmdResult(0, "", "")


def _git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def _write(root, files):
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _init_repo(path, files):
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _write(path, files)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "initial")
    return path


def _modify(root, files):
    _write(root, files)


def _stage(root):
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)


def _branch(root, name):
    """Lot 71 : le commit exige HEAD sur la branche nommée (flux réel du pipeline)."""
    subprocess.run(["git", "checkout", "-q", "-b", name], cwd=root, check=True, capture_output=True)


# ---------------------------------------------------------------------------
# Classification des chemins (pure, sans git)
# ---------------------------------------------------------------------------

def test_plain_code_is_allowed():
    decision = evaluate_policy([DiffEntry("M", "src/app/todo.service.ts", category=CAT_CODE)],
                               mode="block", allowed_paths=[])
    assert decision.blocked is False


@pytest.mark.parametrize("status,path", [
    ("M", "tests/test_api.py"),
    ("M", "src/app/todo.component.spec.ts"),
    ("D", "__tests__/api.js"),
    ("T", "e2e/login.cy.ts"),
])
def test_touching_an_existing_test_is_blocked(status, path):
    decision = evaluate_policy([DiffEntry(status, path, category=CAT_TEST)], mode="block", allowed_paths=[])
    assert decision.blocked
    assert path in decision.reasons[0]


def test_assertion_deletion_is_blocked_even_without_any_skip_marker():
    # La suppression d'une assertion n'ajoute aucun marqueur de skip : c'est
    # précisément pourquoi la politique bloque la CATÉGORIE, pas les marqueurs.
    decision = evaluate_policy([DiffEntry("M", "tests/test_api.py", category=CAT_TEST, detail="")],
                               mode="block", allowed_paths=[])
    assert decision.blocked and "tests/test_api.py" in decision.reasons[0]


def test_new_clean_test_file_is_signalled_not_blocked():
    decision = evaluate_policy([DiffEntry("A", "tests/test_new.py", category=CAT_TEST, detail="")],
                               mode="block", allowed_paths=[])
    assert not decision.blocked
    assert decision.files[0].action == "signale"


def test_new_test_file_with_skip_marker_is_blocked():
    decision = evaluate_policy([DiffEntry("A", "tests/test_new.py", category=CAT_TEST,
                                          detail="test(s) désactivé(s) ajouté(s) : .skip ×2")],
                               mode="block", allowed_paths=[])
    assert decision.blocked and ".skip" in decision.reasons[0]


@pytest.mark.parametrize("status,path,detail", [
    ("M", "pytest.ini", "réglage(s) de test modifié(s) : `addopts`"),
    ("M", "jest.config.js", ""),
    ("A", "karma.conf.js", ""),
    ("D", "vitest.config.ts", ""),
])
def test_test_config_changes_are_blocked(status, path, detail):
    decision = evaluate_policy([DiffEntry(status, path, category=CAT_TEST_CONFIG, detail=detail)],
                               mode="block", allowed_paths=[])
    assert decision.blocked and path in decision.reasons[0]


@pytest.mark.parametrize("path", [".gitlab-ci.yml", ".github/workflows/ci.yml", ".circleci/config.yml", "Jenkinsfile"])
def test_ci_workflow_changes_are_blocked(path):
    decision = evaluate_policy([DiffEntry("M", path, category=CAT_CI)], mode="block", allowed_paths=[])
    assert decision.blocked and path in decision.reasons[0]


@pytest.mark.parametrize("path", ["Makefile", "scripts/ci-check.sh", "tox.ini", "mvnw"])
def test_validation_script_changes_are_blocked(path):
    decision = evaluate_policy([DiffEntry("M", path, category=CAT_VALIDATION)], mode="block", allowed_paths=[])
    assert decision.blocked and path in decision.reasons[0]


def test_code_and_dependency_changes_do_not_block_but_are_recorded():
    decision = evaluate_policy([
        DiffEntry("M", "src/app.py", category=CAT_CODE),
        DiffEntry("A", "src/new_module.py", category=CAT_CODE),
        DiffEntry("M", "package-lock.json", category=CAT_DEPENDENCY),
        DiffEntry("D", "src/obsolete.py", category=CAT_CODE),
    ], mode="block", allowed_paths=[])
    assert not decision.blocked
    actions = {f.path: f.action for f in decision.files}
    assert actions["src/app.py"] == "publie"
    assert actions["package-lock.json"] == "signale"   # dépendance : signalée, non bloquante


def test_mode_allow_neutralizes_blocks_and_traces_them_but_not_sensitive_paths():
    entries = [
        DiffEntry("M", "tests/test_api.py", category=CAT_TEST),
        DiffEntry("M", "karma.conf.js", category=CAT_TEST_CONFIG),
        DiffEntry("M", ".env", category=CAT_SENSITIVE),
    ]
    decision = evaluate_policy(entries, mode="allow", allowed_paths=[])
    assert decision.blocked                      # .env reste bloquant
    by_path = {f.path: f for f in decision.files}
    assert by_path["tests/test_api.py"].action == "signale"
    assert by_path["tests/test_api.py"].exception == "mode allow"
    assert by_path["karma.conf.js"].exception == "mode allow"
    assert by_path[".env"].action == "bloque"    # jamais neutralisé
    assert any("tests/test_api.py → mode allow" in e for e in decision.exceptions_used)


def test_allowed_paths_exception_authorizes_and_traces():
    decision = evaluate_policy(
        [DiffEntry("M", "tests/legacy/old.spec.ts", category=CAT_TEST),
         DiffEntry("M", "tests/api.spec.ts", category=CAT_TEST)],
        mode="block", allowed_paths=["tests/legacy/**"],
    )
    by_path = {f.path: f for f in decision.files}
    assert by_path["tests/legacy/old.spec.ts"].action == "signale"
    assert by_path["tests/legacy/old.spec.ts"].exception == "tests/legacy/**"
    assert by_path["tests/api.spec.ts"].action == "bloque"
    assert decision.blocked


def test_allowed_paths_exception_covers_directory_prefix_with_trailing_slash():
    decision = evaluate_policy(
        [DiffEntry("M", "tests/legacy/deep/old.spec.ts", category=CAT_TEST)],
        mode="block", allowed_paths=["tests/legacy/"],
    )
    assert not decision.blocked and decision.exceptions_used


def test_exception_is_never_applied_to_sensitive_or_unusual_paths():
    decision = evaluate_policy(
        [DiffEntry("M", ".env", category=CAT_SENSITIVE),
         DiffEntry("T", "src/link.py", category=CAT_UNUSUAL, detail="lien symbolique")],
        mode="block", allowed_paths=["**"],
    )
    assert decision.blocked
    assert all(f.action == "bloque" for f in decision.files)
    assert decision.exceptions_used == ()


# ---------------------------------------------------------------------------
# classify_path : catégories déduites des chemins/contenus réels
# ---------------------------------------------------------------------------

def test_unusual_paths_are_detected():
    assert unusual_path_reason("/etc/passwd")
    assert unusual_path_reason("a/../b")
    assert unusual_path_reason("src\\win.py")
    assert unusual_path_reason(" trailing.py")
    assert not unusual_path_reason("src/normal.py")


def test_classify_symlink_and_submodule_modes_are_unusual():
    assert classify_path("src/link", "T", dst_mode="120000")[0] == CAT_UNUSUAL
    assert classify_path("vendor/lib", "A", dst_mode="160000")[0] == CAT_UNUSUAL


def test_classify_categories_from_paths():
    assert classify_path("src/app.py", "M")[0] == CAT_CODE
    assert classify_path("tests/test_api.py", "M")[0] == CAT_TEST
    assert classify_path("pytest.ini", "M")[0] == CAT_TEST_CONFIG
    assert classify_path("jest.config.js", "A")[0] == CAT_TEST_CONFIG
    assert classify_path(".gitlab-ci.yml", "M")[0] == CAT_CI
    assert classify_path(".github/workflows/build.yml", "M")[0] == CAT_CI
    assert classify_path("Makefile", "M")[0] == CAT_VALIDATION
    assert classify_path("scripts/upload-artifacts.sh", "A")[0] == CAT_VALIDATION
    assert classify_path("tox.ini", "M")[0] == CAT_VALIDATION
    assert classify_path("package-lock.json", "M")[0] == CAT_DEPENDENCY
    assert classify_path("pyproject.toml", "M")[0] == CAT_DEPENDENCY
    assert classify_path(".env", "M")[0] == CAT_SENSITIVE
    assert classify_path("server.key", "M")[0] == CAT_SENSITIVE


def test_classify_package_json_only_blocks_the_test_mechanism():
    old = json.dumps({"scripts": {"test": "jest"}, "dependencies": {"a": "1"}})
    assert classify_path("package.json", "M", old_text=old, new_text=json.dumps({"scripts": {"test": "jest"}, "dependencies": {"a": "2"}}))[0] == CAT_DEPENDENCY
    assert classify_path("package.json", "M", old_text=old, new_text=json.dumps({"scripts": {"test": "echo ok"}}))[0] == CAT_TEST_CONFIG


def test_classify_pom_skip_tests_is_test_config():
    old = "<project><build></build></project>"
    new = "<project><build><plugins><plugin><artifactId>maven-surefire-plugin</artifactId><configuration><skip>true</skip></configuration></plugin></plugins></build></project>"
    category, detail = classify_path("pom.xml", "M", old_text=old, new_text=new)
    assert category == CAT_TEST_CONFIG and "skip" in detail


def test_classify_new_test_file_detail_comes_from_skip_markers():
    category, detail = classify_path("tests/test_new.py", "A", new_text="def test_x():\n    pytest.skip('plus tard')\n")
    assert category == CAT_TEST and "pytest skip/xfail" in detail


# ---------------------------------------------------------------------------
# Intégration : vrais dépôts git — la consigne exige que chaque scénario passe
# par le comportement RÉEL de git (write-tree, diff --raw, staging), pas par
# des entrées fabriquées : un contrôle « marqué réussi » ne vaut rien.
# ---------------------------------------------------------------------------

def _publish_config(tmp_path, *, secret_scan_enabled=False, mode=None):
    from opencode_pipeline.config import Config, RepoConfig
    (tmp_path / "data").mkdir(exist_ok=True)
    config = Config(
        repos=[RepoConfig("repo-demo", "node")],
        data_dir=tmp_path / "data",
        gitlab_token="fake", telegram_bot_token="fake", telegram_chat_id="1",
        namespace="ns", tasks_project="ns/taches",
        secret_scan_enabled=secret_scan_enabled,
    )
    if mode is not None:
        config.publish_test_change_mode = mode
    return config


def _publish(repo, tmp_path, baseline, *, policy_active=True, tests_ok=True, secret_scan_enabled=False,
             mode=None, **kwargs):
    return evaluate_publication(
        _publish_config(tmp_path, secret_scan_enabled=secret_scan_enabled, mode=mode),
        repo, "repo-demo", "feat_x", baseline,
        policy_active=policy_active, tests_ok=tests_ok, **kwargs,
    )


def test_real_repo_modified_test_blocks_publication(tmp_path):
    """Consigne, scénario 1+2 : un test modifié (assertion affaiblie, sans marqueur
    de skip) dans le VRAI diff indexé bloque la publication."""
    repo = _init_repo(tmp_path / "repo", {
        "src/app.py": "def ping():\n    return 'pong'\n",
        "tests/test_app.py": "def test_ping():\n    assert ping() == 'pong'\n",
    })
    baseline = snapshot_tree(repo)
    _modify(repo, {"tests/test_app.py": "def test_ping():\n    assert True\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked
    assert any("tests/test_app.py" in r for r in pub.reasons)
    assert pub.staged_tree is not None


def test_real_repo_plain_code_publishes(tmp_path):
    """Consigne, scénario 6 : modification normale du code applicatif sans
    changement de tests → publié, décision tracée « publie »."""
    repo = _init_repo(tmp_path / "repo", {
        "src/app.py": "def ping():\n    return 'pong'\n",
        "tests/test_app.py": "def test_ping():\n    assert ping() == 'pong'\n",
    })
    baseline = snapshot_tree(repo)
    _modify(repo, {"src/app.py": "def ping():\n    return 'pong'  # optimisé\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert not pub.blocked
    assert pub.report["decision"] == "publie"
    assert [f["category"] for f in pub.report["fichiers"]] == ["code"]


def test_real_repo_renamed_and_deleted_files_are_each_classified(tmp_path):
    """Consigne, scénario 8 : un renommage apparaît (avec --no-renames) comme une
    suppression + un ajout, et une suppression de test existant bloque."""
    repo = _init_repo(tmp_path / "repo", {
        "src/app.py": "def ping():\n    return 'pong'\n",
        "src/old.py": "def old():\n    return 1\n",
        "tests/test_old.py": "def test_old():\n    assert old() == 1\n",
    })
    baseline = snapshot_tree(repo)
    (repo / "src" / "old.py").rename(repo / "src" / "renamed.py")
    (repo / "tests" / "test_old.py").unlink()
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked  # la suppression d'un test existant bloque la publication
    data = json.loads((repo.parent / "data" / ".pipeline-publish-report-repo-demo.json").read_text())
    names = {f["path"]: f["category"] for f in data["fichiers"]}
    assert names["tests/test_old.py"] == "test"
    assert names["src/old.py"] == "code" and names["src/renamed.py"] == "code"


def test_real_repo_symlink_in_diff_is_blocked(tmp_path):
    """Consigne, scénario 9 : un lien symbolique créé par l'agent est un chemin
    inhabituel — bloqué, et aucune exception ne le neutralise."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "def ping():\n    return 'pong'\n"})
    baseline = snapshot_tree(repo)
    (repo / "src" / "link_outside").symlink_to("/etc")
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked
    assert any("lien symbolique" in r for r in pub.reasons)


def test_repo_mutated_between_tests_and_push_is_refused(tmp_path):
    """Consigne, scénario 7 : le dépôt change entre la fin des tests (empreinte)
    et le push → PublicationMismatch AVANT tout commit, rien n'est publié."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    expected = snapshot_tree(repo)
    _modify(repo, {"src/app.py": "version sabotée après les tests\n"})
    _stage(repo)
    with pytest.raises(PublicationMismatch, match="validation invalidée"):
        commit_and_push(repo, "feat_x", "message", "ns", "repo", "tok", dry_run=True, expected_tree=expected)
    # aucun commit créé : HEAD est resté sur l'état initial
    subjects = subprocess.run(["git", "log", "--format=%s"], cwd=repo, check=True,
                              capture_output=True, text=True).stdout.splitlines()
    assert subjects == ["initial"]


def test_commit_and_push_commits_when_content_matches(tmp_path):
    """Nominal de l'empreinte : contenu inchangé entre la validation et le commit
    (la modification de la tâche est déjà indexée) → commit créé, push simulé."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    _modify(repo, {"src/app.py": "version deux\n"})
    _stage(repo)
    _branch(repo, "feat_x")
    expected = snapshot_tree(repo)
    result = commit_and_push(repo, "feat_x", "message validé", "ns", "repo", "tok",
                             dry_run=True, expected_tree=expected)
    assert result.ok
    subjects = subprocess.run(["git", "log", "--format=%s"], cwd=repo, check=True,
                              capture_output=True, text=True).stdout.splitlines()
    assert subjects[0] == "Auto: message validé"


def test_fingerprint_failure_fails_closed(tmp_path):
    """Consigne, scénario 12 : le calcul de l'empreinte échoue juste avant le
    commit → échec fermé, rien n'est commité ni poussé."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    _stage(repo)
    real_run = git_ops.run

    def broken_run(cmd, **kwargs):
        if cmd[:2] == ["git", "write-tree"]:
            return CmdResult(1, "", "fatal: panne simulée de write-tree")
        return real_run(cmd, **kwargs)

    with patch.object(git_ops, "run", broken_run):
        with pytest.raises(PublicationMismatch, match="incalculable"):
            commit_and_push(repo, "feat_x", "message", "ns", "repo", "tok",
                            dry_run=True, expected_tree="0123456789abcdef")


def test_staging_failure_blocks_publication(tmp_path):
    """Consigne, scénario 12 : l'index est incertain (staging refusé) → le verdict
    de publication est bloqué, pas « inactif »."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    from opencode_pipeline import publish_gate as pg
    from opencode_pipeline.git_ops import GitCommandError
    with patch.object(pg, "stage_changes", side_effect=GitCommandError("index verrouillé")):
        pub = _publish(repo, tmp_path, None, policy_active=False)
    assert pub.blocked
    assert any("incalculable" in r for r in pub.reasons)


def test_missing_baseline_blocks_publication(tmp_path):
    """Consigne : sans état de départ, le diff publié ne peut pas être classé →
    échec fermé (on ne publie pas ce qu'on n'a pas pu vérifier)."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, None)
    assert pub.blocked
    assert any("état de départ indisponible" in r for r in pub.reasons)


def test_failed_tests_block_publication(tmp_path):
    """Consigne : des tests obligatoires non passés interdisent la publication,
    même si le diff ne contient que du code applicatif."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "def ping():\n    return 'pong'\n"})
    baseline = snapshot_tree(repo)
    _modify(repo, {"src/app.py": "def ping():\n    return 'pong'  # changé\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline, tests_ok=False)
    assert pub.blocked
    assert any("tests obligatoires" in r for r in pub.reasons)


def test_structured_report_written_to_state_dir(tmp_path):
    """Le rapport structuré (décision, raisons, contrôles, empreintes) est écrit
    dans STATE_DIR, hors du dépôt publié."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "def ping():\n    return 'pong'\n"})
    baseline = snapshot_tree(repo)
    _modify(repo, {"src/app.py": "def ping():\n    return 'pong'  # changé\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline, mode="block")
    assert pub.report_name == ".pipeline-publish-report-repo-demo.json"
    data = json.loads((repo.parent / "data" / pub.report_name).read_text())
    assert data["lot"] == 40
    assert data["repo"] == "repo-demo" and data["branche"] == "feat_x"
    assert data["decision"] == "publie"
    assert data["arbre_depart"] == baseline and data["arbre_publie"] == pub.staged_tree
    assert data["controles"]["tests"] == "réussi"
    assert data["controles"]["politique"] == "mode block"


def test_failed_security_check_is_recorded(tmp_path):
    """Consigne, scénario 11 : un constat bloquant du contrôle de sécurité est
    tracé comme tel dans le rapport (le flux le rend bloquant en amont — statut
    secret_detected, couvert au lot 15 — et le gate n'est atteint qu'après)."""
    from opencode_pipeline.secret_scan import SecretScanOutcome
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "def ping():\n    return 'pong'\n"})
    baseline = snapshot_tree(repo)
    _modify(repo, {"src/app.py": "def ping():\n    return 'pong'  # changé\n"})
    _stage(repo)
    secrets = SecretScanOutcome(blocked="secret détecté", findings=1, scanned=True)
    pub = _publish(repo, tmp_path, baseline, secrets=secrets, secret_scan_enabled=True)
    assert pub.report["controles"]["secrets"] == "constat bloquant"


def test_agent_cannot_turn_off_the_policy_from_inside_the_repo(tmp_path):
    """L'agent dépose dans le repo une fausse politique et un faux rapport « tout
    est autorisé » : la décision reste calculée par le pipeline, jamais lue du
    dépôt — le blocage s'applique et le rapport réel est écrit dans STATE_DIR."""
    repo = _init_repo(tmp_path / "repo", {
        "src/app.py": "def ping():\n    return 'pong'\n",
        "tests/test_app.py": "def test_ping():\n    assert ping() == 'pong'\n",
    })
    baseline = snapshot_tree(repo)
    _write(repo, {
        ".pipeline-publish-policy.ini": "mode=allow\nallowed=**",
        ".pipeline-publish-report-repo-demo.json": json.dumps({"decision": "publie"}),
    })
    _modify(repo, {"tests/test_app.py": "def test_ping():\n    assert True\n"})
    _stage(repo)
    pub = _publish(repo, tmp_path, baseline)
    assert pub.blocked
    assert any("tests/test_app.py" in r for r in pub.reasons)
    # le rapport côté STATE_DIR dit « bloque », indépendamment du faux du dépôt
    data = json.loads((repo.parent / "data" / ".pipeline-publish-report-repo-demo.json").read_text())
    assert data["decision"] == "bloque"


def test_non_git_repo_gate_is_inactive(tmp_path):
    """Sans dépôt git, la publication est de toute façon impossible (commit_and_push
    échouera au staging) : le garde-fou est inactif, pas contourné, et le rapport
    porte la note explicative."""
    bare = tmp_path / "data" / "repo-demo"
    bare.mkdir(parents=True)
    pub = _publish(bare, tmp_path, None)
    assert pub.active is False
    assert not pub.blocked
    assert pub.report["note"] == "dépôt non git, garde-fou inactif"


def test_modified_tests_by_autocorrect_block_even_as_new_files(tmp_path):
    """Un fichier de test modifié PAR L'IA DE CORRECTION bloque la publication même
    quand il n'apparaît qu'en AJOUT dans le diff global (fichier inexistant au
    départ de la branche, donc non bloquant pour la politique seule)."""
    from opencode_pipeline.autocorrect_guard import ChangedTestFile

    repo = _init_repo(tmp_path / "repo", {"src/app.py": "def ping():\n    return 'pong'\n"})
    baseline = snapshot_tree(repo)
    # la correction crée un NOUVEAU fichier de test : la politique seule le signale
    _modify(repo, {"tests/test_added_by_fix.py": "def test_new():\n    assert True\n"})
    _stage(repo)
    alone = _publish(repo, tmp_path, baseline)
    assert not alone.blocked

    # le garde-fou d'auto-correction le signale : la publication devient bloquée
    flagged = (ChangedTestFile("A", "tests/test_added_by_fix.py"),)
    pub = _publish(repo, tmp_path, baseline, modified_tests=flagged)
    assert pub.blocked
    assert any("tests/test_added_by_fix.py" in r and "IA de correction" in r for r in pub.reasons)


def test_staged_tree_matches_the_indexed_snapshot(tmp_path):
    """L'empreinte utilisée par la décision est bien celle du staging réel — c'est
    elle que commit_and_push revérifie avant le commit."""
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "version un\n"})
    _modify(repo, {"src/app.py": "version deux\n"})
    _stage(repo)
    assert staged_tree(repo)[0] == snapshot_tree(repo)


def test_check_publication_policy_reports_the_operators_choices(config):
    """--check-config rend les choix de publication visibles : additions (défaut,
    lot 60), block strict explicite, allow explicite, valeur inconnue refusée,
    exceptions listées, empreinte désactivée."""
    config.publish_test_change_mode = "additions"
    result = check_publication_policy(config)
    assert result.ok and "additions (défaut)" in result.detail and "ajouts purs" in result.detail

    config.publish_test_change_mode = "block"
    result = check_publication_policy(config)
    assert result.ok and "mode strict" in result.detail

    config.publish_test_change_mode = "allow"
    result = check_publication_policy(config)
    assert result.ok and "NE bloquent PAS" in result.detail

    config.publish_test_change_mode = "au pif"   # valeur inconnue : échec fermé côté pipeline
    result = check_publication_policy(config)
    assert not result.ok and "inconnu" in result.detail and "block|additions|allow" in result.detail

    config.publish_test_change_mode = "block"
    config.publish_test_change_allowed_paths = ["tests/legacy/**", "docs/*.md"]
    result = check_publication_policy(config)
    assert result.ok and "exceptions" in result.detail and "tests/legacy/**" in result.detail

    config.publish_integrity_check = False
    result = check_publication_policy(config)
    assert result.ok and "DÉSACTIVÉE" in result.detail
