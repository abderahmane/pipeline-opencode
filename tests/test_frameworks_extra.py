"""Contrats de 5 familles de frameworks ; aucun réseau ni SDK réel requis."""
from __future__ import annotations

from pathlib import Path

import pytest

from opencode_pipeline import agent_server, config, config_check, tests_runner
from opencode_pipeline.git_ops import CmdResult


@pytest.mark.parametrize(("alias", "expected"), [
    ("laravel", "php"), ("symfony", "php"),
    ("aspnet", "dotnet"), ("aspnetcore", "dotnet"), ("asp-net-core", "dotnet"),
    ("gin", "go"), ("fiber", "go"), ("echo", "go"),
    ("axum", "rust"), ("actix", "rust"), ("actix-web", "rust"),
    ("rails", "ruby"), ("ruby-on-rails", "ruby"),
])
def test_alias_type(alias, expected):
    assert config._parse_repos(f"example:{alias}:main")[0].type == expected
    assert expected in tests_runner.KNOWN_REPO_TYPES


def _spy(monkeypatch, *, fail_command=None):
    calls = []
    def fake(command, cwd, timeout, env):
        calls.append((command, env))
        return CmdResult(1 if command == fail_command else 0, "", "failed" if command == fail_command else "")
    monkeypatch.setattr(tests_runner, "run", fake)
    return calls


def test_php_laravel(monkeypatch, tmp_path):
    (tmp_path / "artisan").touch()
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "php", 10).ok
    assert calls[0][0] == ["php", "artisan", "test", "--no-ansi"]


@pytest.mark.parametrize(("path", "expected"), [
    ("bin/phpunit", ["php", "bin/phpunit"]),
    ("vendor/bin/phpunit", ["php", "vendor/bin/phpunit"]),
    ("vendor/bin/pest", ["php", "vendor/bin/pest"]),
])
def test_php_alternatives(monkeypatch, tmp_path, path, expected):
    file = tmp_path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.touch()
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "php", 10).ok
    assert calls[0][0] == expected


def test_php_without_runner_fails_closed(monkeypatch, tmp_path):
    calls = _spy(monkeypatch)
    result = tests_runner.run_tests(tmp_path, "php", 10)
    assert result.exit_code == 2 and "introuvable" in result.stderr
    assert calls == []


def test_dotnet_does_not_restore(monkeypatch, tmp_path):
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "dotnet", 10).ok
    assert calls[0][0] == ["dotnet", "test", "--no-restore", "--nologo"]


def test_go_no_network_for_dependencies(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "fake-secret")
    monkeypatch.setenv("GOPROXY", "https://outside.invalid")
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "go", 10).ok
    cmd, env = calls[0]
    assert cmd == ["go", "test", "./..."]
    assert env["GOPROXY"] == "off" and env["GOTOOLCHAIN"] == "local"
    assert "OPENAI_API_KEY" not in env


@pytest.mark.parametrize("lock", [False, True])
def test_rust_offline_lock_optional(monkeypatch, tmp_path, lock):
    if lock:
        (tmp_path / "Cargo.lock").touch()
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "rust", 10).ok
    cmd, env = calls[0]
    assert cmd == ["cargo", "test", "--offline"] + (["--locked"] if lock else [])
    assert env["CARGO_NET_OFFLINE"] == "true" and env["RUSTUP_AUTO_INSTALL"] == "0"


def test_rails_minitest_and_rspec(monkeypatch, tmp_path):
    (tmp_path / "Gemfile").touch()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/rails").touch()
    (tmp_path / "spec").mkdir()
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "ruby", 10).ok
    assert [cmd for cmd, _ in calls] == [["bundle", "exec", "rails", "test"], ["bundle", "exec", "rspec"]]


def test_rspec_only_and_fail_fast(monkeypatch, tmp_path):
    (tmp_path / "Gemfile").touch()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/rails").touch()
    (tmp_path / "spec").mkdir()
    failure = ["bundle", "exec", "rails", "test"]
    calls = _spy(monkeypatch, fail_command=failure)
    assert not tests_runner.run_tests(tmp_path, "ruby", 10).ok
    assert [cmd for cmd, _ in calls] == [failure]
    (tmp_path / "bin/rails").unlink()
    calls = _spy(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "ruby", 10).ok
    assert [cmd for cmd, _ in calls] == [["bundle", "exec", "rspec"]]


def test_ruby_without_suite_fails_closed(monkeypatch, tmp_path):
    calls = _spy(monkeypatch)
    result = tests_runner.run_tests(tmp_path, "ruby", 10)
    assert result.exit_code == 2 and calls == []


def test_agent_commands_and_preflight_contract():
    for repo_type, tools in {
        "php": ("php",), "dotnet": ("dotnet",), "go": ("go",),
        "rust": ("cargo", "rustc"), "ruby": ("ruby", "bundle"),
    }.items():
        assert config_check._TOOLS_BY_REPO_TYPE[repo_type] == tools
    assert {"php", "dotnet", "go", "cargo", "bundle"} <= agent_server.ALLOWED_COMMANDS
    assert agent_server.allowed_commands({"AGENT_ROLE": "scanner"}) == agent_server.SCANNER_COMMANDS
    result = config_check.check_tools_installed(
        type("Config", (), {"repos": [config.RepoConfig("x", "rust")]})(),
        agent_tools={"opencode": True, "cargo": False, "rustc": True},
    )
    assert any(not item.ok and "cargo" in item.label for item in result)
    # Un outil absent du /health ne doit PAS être "trouvé" dans le conteneur pipeline.
    missing = config_check.check_tools_installed(
        type("Config", (), {"repos": [config.RepoConfig("x", "rust")]})(),
        agent_tools={"opencode": True, "rustc": True},
    )
    assert any(not item.ok and "cargo" in item.label for item in missing)


def test_existing_types_unchanged():
    assert config._parse_repos("api:gradle,core:kotlin,old:spring,rest:fastapi")[0].type == "gradle"
    assert config._parse_repos("api:gradle,core:kotlin,old:spring,rest:fastapi")[1].type == "gradle"
    assert config._parse_repos("api:gradle,core:kotlin,old:spring,rest:fastapi")[2].type == "spring"
    assert config._parse_repos("api:gradle,core:kotlin,old:spring,rest:fastapi")[3].type == "python"


def test_optional_compose_image_never_pulls():
    root = Path(__file__).resolve().parents[1]
    overlay = (root / "docker-compose.frameworks.yml").read_text()
    assert "pull_policy: never" in overlay
    assert "OPENCODE_FRAMEWORKS_AGENT_IMAGE" in overlay
    assert "FRAMEWORKS.md docker-compose.frameworks.yml" in (root / "Dockerfile.test").read_text()
    assert "Gradle" in (root / "FRAMEWORKS.md").read_text()
