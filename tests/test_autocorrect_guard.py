"""Tests du garde-fou « fichiers de test modifiés par l'auto-correction »
(opencode_pipeline.autocorrect_guard et son branchement dans _test_with_autocorrect).

Vrais dépôts git locaux, comme test_git_ops.py : c'est le comportement réel de
`git write-tree` / `git diff <arbre> <arbre>` qui est vérifié, pas un mock."""
from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from opencode_pipeline.autocorrect_guard import (
    ChangedTestFile,
    _parse_name_status,
    changed_test_files,
    is_test_path,
    modified_tests_issue_note,
    modified_tests_mr_section,
    snapshot_tree,
)
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import _test_with_autocorrect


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


# ---------------------------------------------------------------------------
# is_test_path / _parse_name_status
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    "src/test/java/com/acme/TodoServiceTest.java",
    "src/main/java/com/acme/TodoRepositoryIT.java",
    "src/app/todo/todo.component.spec.ts",
    "lib/math.test.js",
    "__tests__/api.js",
    "tests/test_api.py",
    "pkg/api_test.py",
    "conftest.py",
    "karma.conf.js",
    "jest.config.ts",
    "e2e/login.cy.ts",
])
def test_is_test_path_recognizes_test_files(path):
    assert is_test_path(path)


@pytest.mark.parametrize("path", [
    "src/app/todo/todo.component.ts",
    "src/main/java/com/acme/TodoService.java",
    "src/main/java/com/acme/TestDataFactory.java",
    "src/contest.py",
    "src/latest.js",
    "README.md",
    "package.json",
])
def test_is_test_path_ignores_production_code(path):
    assert not is_test_path(path)


def test_parse_name_status_handles_spaces_and_trailing_nul():
    assert _parse_name_status("M\0tests/test a.py\0D\0src/b.js\0") == [("M", "tests/test a.py"), ("D", "src/b.js")]
    assert _parse_name_status("") == []


# ---------------------------------------------------------------------------
# snapshot_tree / changed_test_files (vrais dépôts git)
# ---------------------------------------------------------------------------

def test_snapshot_tree_is_none_outside_a_git_repo(tmp_path):
    assert snapshot_tree(tmp_path) is None


def test_changed_test_files_lists_only_test_files_changed_since_the_snapshot(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.js": "v1", "src/app.test.js": "expect(1)", "tests/old_case.js": "x"})
    before = snapshot_tree(repo)
    _write(repo, {"src/app.js": "v2", "src/app.test.js": "expect(true)", "src/new.spec.ts": "it()"})
    (repo / "tests" / "old_case.js").unlink()

    changes = changed_test_files(repo, before)
    assert sorted((c.status, c.path) for c in changes) == [
        ("A", "src/new.spec.ts"), ("D", "tests/old_case.js"), ("M", "src/app.test.js"),
    ]


def test_changed_test_files_is_empty_when_nothing_changed(tmp_path):
    repo = _init_repo(tmp_path / "repo", {"tests/test_x.py": "assert 1"})
    before = snapshot_tree(repo)
    assert changed_test_files(repo, before) == ()


def test_changing_the_package_json_test_script_is_flagged_but_not_a_dependency_bump(tmp_path):
    pkg = {"name": "app", "scripts": {"test": "jest"}, "dependencies": {"a": "1.0.0"}}
    repo = _init_repo(tmp_path / "repo", {"package.json": json.dumps(pkg)})
    before = snapshot_tree(repo)

    _write(repo, {"package.json": json.dumps({**pkg, "dependencies": {"a": "2.0.0"}})})
    assert changed_test_files(repo, before) == ()

    _write(repo, {"package.json": json.dumps({**pkg, "scripts": {"test": "echo ok"}})})
    changes = changed_test_files(repo, before)
    assert [(c.status, c.path) for c in changes] == [("M", "package.json")]
    assert "echo ok" in changes[0].detail


# ---------------------------------------------------------------------------
# Branchement dans _test_with_autocorrect
# ---------------------------------------------------------------------------

def _fake_tests(failures_before_success):
    calls = {"n": 0}

    def fake_run_tests(repo_dir, repo_type, timeout):
        calls["n"] += 1
        return CmdResult(0, "ok", "") if calls["n"] > failures_before_success else CmdResult(1, "", "AssertionError")

    return fake_run_tests


def _fake_fix(files):
    def fake_run_task(repo_dir, prompt, model, timeout, log_file, **kwargs):
        _write(repo_dir, files)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text("fix")
        return 0, "fix"

    return fake_run_task


def test_autocorrect_reports_tests_changed_by_the_fix_but_not_those_written_by_the_task(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1", "tests/test_app.py": "assert app() == 1"})
    _write(repo, {"src/app.py": "v2", "tests/test_new.py": "assert new() == 1"})  # travail de la TÂCHE
    config.test_fix_max_attempts = 2
    fix = _fake_fix({"tests/test_app.py": "assert True", "src/app.py": "v3"})  # test affaibli par la correction

    with patch("opencode_pipeline.pipeline.run_tests", _fake_tests(1)), \
         patch("opencode_pipeline.pipeline.run_task", fix):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert outcome.result.ok and outcome.attempts == 1
    assert [(c.status, c.path) for c in outcome.modified_tests] == [("M", "tests/test_app.py")]


def test_autocorrect_fixing_only_the_code_reports_nothing(config, tmp_path):
    repo = _init_repo(tmp_path / "repo", {"src/app.py": "v1", "tests/test_app.py": "assert app() == 1"})
    config.test_fix_max_attempts = 2
    with patch("opencode_pipeline.pipeline.run_tests", _fake_tests(1)), \
         patch("opencode_pipeline.pipeline.run_task", _fake_fix({"src/app.py": "v2"})):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert outcome.result.ok and outcome.modified_tests == ()


def test_autocorrect_reports_nothing_when_tests_still_fail(config, tmp_path):
    """Rien n'est poussé dans ce cas : inutile de signaler quoi que ce soit."""
    repo = _init_repo(tmp_path / "repo", {"tests/test_app.py": "assert app() == 1"})
    config.test_fix_max_attempts = 1
    with patch("opencode_pipeline.pipeline.run_tests", _fake_tests(99)), \
         patch("opencode_pipeline.pipeline.run_task", _fake_fix({"tests/test_app.py": "assert True"})):
        outcome = _test_with_autocorrect(config, "todo-backend", repo, "node")

    assert not outcome.result.ok and outcome.modified_tests == ()


def test_autocorrect_takes_no_snapshot_when_tests_pass_first_try(config, tmp_path):
    snapshot = MagicMock()
    with patch("opencode_pipeline.pipeline.run_tests", lambda *a, **k: CmdResult(0, "ok", "")), \
         patch("opencode_pipeline.pipeline.run_task") as fix_mock, \
         patch("opencode_pipeline.pipeline.snapshot_tree", snapshot):
        result, attempts, modified_tests, *_ = _test_with_autocorrect(config, "todo-backend", tmp_path, "node")

    assert result.ok and attempts == 0 and modified_tests == ()
    snapshot.assert_not_called()
    fix_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Textes : note d'issue et section de MR
# ---------------------------------------------------------------------------

def test_issue_note_lists_files_and_says_the_push_was_not_blocked():
    changes = (
        ChangedTestFile("M", "tests/test_a.py"),
        ChangedTestFile("M", "package.json", "script « test » : `jest` → `echo ok`"),
    )
    note = modified_tests_issue_note("todo-backend", changes, 2, "feat_x")
    assert "`tests/test_a.py` (modifié)" in note and "echo ok" in note
    assert "pas** été bloqué" in note and "feat_x" in note and "2 tentative(s)" in note


def test_mr_section_truncates_long_lists():
    changes = tuple(ChangedTestFile("M", f"tests/test_{i}.py") for i in range(40))
    section = modified_tests_mr_section(changes)
    assert "tests/test_0.py" in section and "tests/test_39.py" not in section
    assert "10 autre(s)" in section


# --- lot 10 : tests désactivés par la config du build ou par des marqueurs ---------------------

import json as _json  # noqa: E402

from opencode_pipeline.autocorrect_guard import (  # noqa: E402
    config_change_detail,
    skip_marker_detail,
)


def test_pom_skip_flags_added_by_the_fix_are_reported():
    old = "<project><properties></properties></project>"
    new = "<project><properties><skipTests>true</skipTests></properties></project>"
    assert "skipTests" in config_change_detail("pom.xml", old, new)
    assert config_change_detail("pom.xml", new, new) is None
    assert config_change_detail("pom.xml", new, old) is None
    assert config_change_detail("pom.xml", old, old.replace("</properties>", "<skipTests>false</skipTests></properties>")) is None
    assert "maven.test.skip" in config_change_detail("pom.xml", old, "<maven.test.skip>true</maven.test.skip>")


def test_maven_config_flags():
    assert "skipTests" in config_change_detail(".mvn/maven.config", "", "-DskipTests\n")
    assert config_change_detail(".mvn/maven.config", "", "-DskipTests=false\n") is None


def test_angular_json_test_target_changes_are_reported_but_not_build_changes():
    def doc(include, budget="1mb"):
        return _json.dumps({"projects": {"app": {"architect": {
            "build": {"options": {"budget": budget}}, "test": {"options": {"include": include}}}}}})
    old = doc(["**/*.spec.ts"])
    assert "app" in config_change_detail("angular.json", old, doc(["src/app/ok.spec.ts"]))
    assert config_change_detail("angular.json", old, doc(["**/*.spec.ts"], budget="2mb")) is None


def test_skip_markers_added_in_test_files():
    assert "xit" in skip_marker_detail("it('a', () => {})", "xit('a', () => {})")
    assert ".only" in skip_marker_detail("it('a')", "it.only('a')")
    assert "fit" in skip_marker_detail("", "fit('a', () => {})")
    assert "@Disabled" in skip_marker_detail("@Test void a()", "@Disabled @Test void a()")
    assert "pytest" in skip_marker_detail("def test_a(): ...", "@pytest.mark.skip\ndef test_a(): ...")
    assert skip_marker_detail("xit('a')", "it('a')") is None
    assert skip_marker_detail("it('a')", "it('a'); it('b')") is None
    assert skip_marker_detail("", "const benefit = profit(1)") is None
