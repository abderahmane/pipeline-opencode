"""Alias JS vers node, alias Django/Flask/FastAPI vers python et commandes npm."""
from __future__ import annotations

import json

import pytest

from opencode_pipeline import config, tests_runner
from opencode_pipeline.git_ops import CmdResult


@pytest.mark.parametrize("alias", [
    "react", "vue", "svelte", "next", "nextjs", "nuxt", "vite", "nest", "nestjs", "express",
])
def test_javascript_aliases_become_node(alias):
    repos = config._parse_repos(f"web:{alias}:develop")
    assert [(r.name, r.type, r.branch) for r in repos] == [("web", "node", "develop")]


@pytest.mark.parametrize("alias", ["django", "fastapi", "flask"])
def test_python_aliases_become_python(alias):
    repos = config._parse_repos(f"web:{alias}:develop")
    assert [(r.name, r.type, r.branch) for r in repos] == [("web", "python", "develop")]


def test_all_aliases_are_covered():
    """Toute évolution de la table des alias demande un test explicite."""
    assert set(config.REPO_TYPE_ALIASES) == {
        "react", "vue", "svelte", "next", "nextjs", "nuxt", "vite", "nest", "nestjs", "express",
        "django", "flask", "fastapi", "kotlin", "ktor",
        "laravel", "symfony", "aspnet", "aspnetcore", "asp-net-core",
        "gin", "fiber", "echo", "axum", "actix", "actix-web", "rails", "ruby-on-rails",
    }


def test_known_types_and_unknown_are_untouched():
    assert config._parse_repos("a:angular,b:Spring")[1].type == "Spring"   # la casse reste stricte
    assert config._parse_repos("a:node")[0].type == "node"


def test_extra_checks_parsing(monkeypatch):
    monkeypatch.delenv("NODE_EXTRA_CHECKS", raising=False)
    assert tests_runner.node_extra_checks() == []
    monkeypatch.setenv("NODE_EXTRA_CHECKS", " lint , build,lint,;rm -rf /,$(id),a b,type:check,,x1,x2,x3,x4")
    assert tests_runner.node_extra_checks() == ["lint", "build", "type:check", "x1", "x2"]


def _repo(tmp_path, scripts):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}))
    (tmp_path / "node_modules").mkdir(exist_ok=True)
    return tmp_path


class _Calls(list):
    """Les commandes d'installation (npm ci / npm install) ne sont pas l'objet de ces tests."""

    def __eq__(self, other):
        return [c for c in self if c[:2] not in (["npm", "ci"], ["npm", "install"])] == other


def _spy(monkeypatch, failing=()):
    calls = _Calls()

    def fake(cmd, cwd, timeout=None, env=None, **kw):
        calls.append(cmd)
        if cmd[:2] == ["npm", "run"] and cmd[2] in failing:
            return CmdResult(1, "out", "boom")
        return CmdResult(0, "ok", "")
    monkeypatch.setattr(tests_runner, "run", fake)
    return calls


def test_default_runs_only_tests(monkeypatch, tmp_path):
    monkeypatch.delenv("NODE_EXTRA_CHECKS", raising=False)
    calls = _spy(monkeypatch)
    res = tests_runner.run_tests(_repo(tmp_path, {"test": "vitest run", "lint": "x"}), "node", 60)
    assert res.ok and calls == [["npm", "test"]]


def test_extra_checks_run_after_tests_and_skip_missing(monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_EXTRA_CHECKS", "lint,build,typecheck")
    calls = _spy(monkeypatch)
    res = tests_runner.run_tests(_repo(tmp_path, {"test": "t", "lint": "l", "build": "b"}), "node", 60)
    assert res.ok
    assert calls == [["npm", "test"], ["npm", "run", "lint"], ["npm", "run", "build"]]


def test_extra_check_failure_fails_and_stops(monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_EXTRA_CHECKS", "lint,build")
    calls = _spy(monkeypatch, failing={"lint"})
    res = tests_runner.run_tests(_repo(tmp_path, {"test": "t", "lint": "l", "build": "b"}), "node", 60)
    assert not res.ok and "npm run lint" in res.stderr and "boom" in res.stderr
    assert ["npm", "run", "build"] not in list(calls)


def test_failed_tests_skip_extra_checks(monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_EXTRA_CHECKS", "lint")
    calls = _Calls()
    monkeypatch.setattr(tests_runner, "run", lambda cmd, cwd, timeout=None, env=None, **kw: calls.append(cmd) or CmdResult(1 if cmd == ["npm", "test"] else 0, "", "red"))
    res = tests_runner.run_tests(_repo(tmp_path, {"test": "t", "lint": "l"}), "node", 60)
    assert not res.ok and calls == [["npm", "test"]]


def test_no_package_json_means_nothing_extra(monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_EXTRA_CHECKS", "lint")
    (tmp_path / "node_modules").mkdir()
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "node", 60).ok and calls == [["npm", "test"]]
