"""Tests de opencode_pipeline.tests_runner."""
from __future__ import annotations

from opencode_pipeline import tests_runner
from opencode_pipeline.git_ops import CmdResult


def test_run_tests_docs_type_forces_success(tmp_path):
    result = tests_runner.run_tests(tmp_path, "docs", 60)
    assert result.ok


def test_run_tests_unknown_type_fails_instead_of_forcing_success(tmp_path):
    """Régression : un type inconnu (faute de frappe, repo absent de la config) donnait un
    succès forcé — du code jamais testé partait en MR."""
    for repo_type in (None, "nodejs", "Spring"):
        result = tests_runner.run_tests(tmp_path, repo_type, 60)
        assert not result.ok, repo_type
        assert "inconnu" in result.stderr, repo_type


def test_run_tests_node_calls_npm_test(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setattr(tests_runner, "run", lambda cmd, cwd, timeout, env=None: captured.append(cmd) or CmdResult(0, "ok", ""))
    (tmp_path / "node_modules").mkdir()  # évite le npm install
    tests_runner.run_tests(tmp_path, "node", 60)
    assert ["npm", "test"] in captured


def test_run_tests_angular_calls_karma_headless(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setattr(tests_runner, "run", lambda cmd, cwd, timeout, env=None: captured.append(cmd) or CmdResult(0, "ok", ""))
    (tmp_path / "node_modules").mkdir()
    tests_runner.run_tests(tmp_path, "angular", 60)
    assert any("ChromeHeadless" in " ".join(c) for c in captured)


def test_run_tests_spring_calls_mvn_test(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setattr(tests_runner, "run", lambda cmd, cwd, timeout, env=None: captured.append(cmd) or CmdResult(0, "ok", ""))
    tests_runner.run_tests(tmp_path, "spring", 60)
    assert ["mvn", "-B", "-q", "test"] in captured


def test_npm_install_skipped_when_node_modules_up_to_date(monkeypatch, tmp_path):
    (tmp_path / "node_modules").mkdir()
    # « à jour » = dernière installation réussie pour ces manifestes (marqueur dans .git)
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / tests_runner._DEPS_MARKER).write_text(tests_runner._deps_fingerprint(tmp_path))
    install_calls = []
    monkeypatch.setattr(
        tests_runner, "run",
        lambda cmd, cwd, timeout, env=None: install_calls.append(cmd) or CmdResult(0, "", ""),
    )
    tests_runner._npm_install_if_needed(tmp_path)
    assert install_calls == []  # node_modules présent, manifestes inchangés depuis l'installation


def test_npm_install_runs_when_node_modules_absent(monkeypatch, tmp_path):
    install_calls = []
    monkeypatch.setattr(
        tests_runner, "run",
        lambda cmd, cwd, timeout, env=None: install_calls.append(cmd) or CmdResult(0, "", ""),
    )
    tests_runner._npm_install_if_needed(tmp_path)
    assert ["npm", "install"] in install_calls


def test_tests_never_receive_pipeline_secrets(monkeypatch, tmp_path):
    """npm test / mvn test / npm install exécutent du code que l'IA a pu écrire
    (tests, scripts d'installation) : ils ne doivent pas voir les tokens."""
    monkeypatch.setenv("GITLAB_TOKEN", "glpat-secret")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    for repo_type in ("node", "angular", "spring"):
        envs = []
        # Lot 83 (B023) : la liste de CETTE itération est figée dans le défaut
        # d'argument de la lambda (évalué à la définition) — sans liaison, la
        # lambda lirait `envs` au moment de l'appel (late-binding).
        monkeypatch.setattr(
            tests_runner, "run",
            lambda cmd, cwd, timeout, env=None, _envs=envs: _envs.append(env) or CmdResult(0, "ok", ""),
        )
        repo = tmp_path / repo_type  # sans node_modules : force aussi `npm install`
        repo.mkdir()
        tests_runner.run_tests(repo, repo_type, 60)

        assert envs, repo_type
        for env in envs:
            assert env is not None, repo_type
            assert "GITLAB_TOKEN" not in env and "TELEGRAM_BOT_TOKEN" not in env, repo_type


def _angular_command(monkeypatch, tmp_path):
    captured = []
    monkeypatch.setattr(tests_runner, "run", lambda cmd, cwd, timeout, env=None: captured.append(cmd) or CmdResult(0, "ok", ""))
    (tmp_path / "node_modules").mkdir(exist_ok=True)
    tests_runner.run_tests(tmp_path, "angular", 60)
    return captured[-1]


def test_angular_browser_defaults_to_chromeheadless(monkeypatch, tmp_path):
    monkeypatch.delenv("ANGULAR_TEST_BROWSER", raising=False)
    assert _angular_command(monkeypatch, tmp_path) == ["npm", "test", "--", "--watch=false", "--browsers=ChromeHeadless"]


def test_angular_browser_can_name_a_custom_no_sandbox_launcher(monkeypatch, tmp_path):
    monkeypatch.setenv("ANGULAR_TEST_BROWSER", "ChromeHeadlessCI")
    assert _angular_command(monkeypatch, tmp_path)[-1] == "--browsers=ChromeHeadlessCI"


def test_angular_browser_rejects_values_that_are_not_a_launcher_name(monkeypatch, tmp_path):
    for bad in ("Chrome Headless", "A;rm -rf /", "--flag", "x$(id)"):
        monkeypatch.setenv("ANGULAR_TEST_BROWSER", bad)
        assert _angular_command(monkeypatch, tmp_path)[-1] == "--browsers=ChromeHeadless", bad


# --- auto-réparation de node_modules (module introuvable) ---------------------------------------------
_MISSING = "[error] Error: Cannot find module '/data/app/node_modules/zod/v4/index.cjs'"


def _installed_repo(tmp_path):
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / ".git").mkdir()
    marker = tmp_path / ".git" / tests_runner._DEPS_MARKER
    marker.write_text(tests_runner._deps_fingerprint(tmp_path) + "\n", encoding="utf-8")
    return marker


def _scripted(monkeypatch, test_results, ci_ok=True):
    calls: list[list[str]] = []
    results = list(test_results)

    def fake(cmd, cwd, timeout=None, env=None, **kw):
        calls.append(cmd[:2])
        if cmd[:2] == ["npm", "ci"]:
            return CmdResult(0 if ci_ok else 1, "", "" if ci_ok else "ENOTFOUND")
        return results.pop(0) if results else CmdResult(0, "ok", "")

    monkeypatch.setattr(tests_runner, "run", fake)
    tests_runner._HEALED.clear()
    return calls


def test_missing_module_triggers_one_clean_reinstall_then_a_retry(monkeypatch, tmp_path):
    marker = _installed_repo(tmp_path)
    calls = _scripted(monkeypatch, [CmdResult(1, "", _MISSING), CmdResult(0, "Tests: 3 passed", "")])
    result = tests_runner.run_tests(tmp_path, "angular", 60)
    assert result.ok
    assert calls == [["npm", "test"], ["npm", "ci"], ["npm", "test"]]
    assert marker.read_text(encoding="utf-8").strip() == tests_runner._deps_fingerprint(tmp_path)   # marqueur reposé


def test_the_repair_happens_only_once_per_repo_and_run(monkeypatch, tmp_path):
    _installed_repo(tmp_path)
    calls = _scripted(monkeypatch, [CmdResult(1, "", _MISSING)] * 3)
    assert not tests_runner.run_tests(tmp_path, "angular", 60).ok
    assert calls == [["npm", "test"], ["npm", "ci"], ["npm", "test"]]
    calls.clear()
    assert not tests_runner.run_tests(tmp_path, "angular", 60).ok   # 2e appel (ex. auto-correction) : pas de nouvelle réinstallation
    assert calls == [["npm", "test"]]


def test_other_failures_do_not_trigger_a_reinstall(monkeypatch, tmp_path):
    _installed_repo(tmp_path)
    calls = _scripted(monkeypatch, [CmdResult(1, "", "AssertionError: expected 1 to equal 2")])
    assert not tests_runner.run_tests(tmp_path, "node", 60).ok
    assert calls == [["npm", "test"]]


def test_a_failing_repair_reports_the_install_failure(monkeypatch, tmp_path):
    _installed_repo(tmp_path)
    calls = _scripted(monkeypatch, [CmdResult(1, "", _MISSING)], ci_ok=False)
    result = tests_runner.run_tests(tmp_path, "angular", 60)
    assert not result.ok and "installation des dépendances npm en échec" in result.stderr
    assert calls == [["npm", "test"], ["npm", "ci"]]
