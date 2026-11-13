"""Type de repo « python » : installation pip dans .venv/site puis pytest ; alias django/flask/fastapi."""
from __future__ import annotations

from opencode_pipeline import agent_server, config, config_check, tests_runner
from opencode_pipeline.git_ops import CmdResult


def _capture(monkeypatch, results=None):
    calls: list[list[str]] = []
    queue = list(results or [])

    def fake_run(cmd, cwd, timeout, env=None):
        calls.append(cmd)
        return queue.pop(0) if queue else CmdResult(0, "ok", "")

    monkeypatch.setattr(tests_runner, "run", fake_run)
    return calls


def test_python_est_un_type_connu():
    assert "python" in tests_runner.KNOWN_REPO_TYPES


def test_alias_frameworks_python():
    repos = config._parse_repos("api:fastapi,site:django,svc:flask,lib:python")
    assert [r.type for r in repos] == ["python"] * 4


def test_python_installe_requirements_puis_lance_pytest(monkeypatch, tmp_path):
    (tmp_path / "requirements.txt").write_text("requests==2.32.3\n", encoding="utf-8")
    calls = _capture(monkeypatch)
    result = tests_runner.run_tests(tmp_path, "python", 60)
    assert result.ok
    install, test = calls
    assert install[:4] == ["python3", "-m", "pip", "install"]
    assert "--target" in install and ".venv/site" in install
    assert install[install.index("-r") + 1] == "requirements.txt"
    assert install[-1] == "pytest"
    assert test[:2] == ["python3", "-c"] and "pytest.main" in test[2]


def test_python_pyproject_sans_requirements_installe_le_projet(monkeypatch, tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    calls = _capture(monkeypatch)
    tests_runner.run_tests(tmp_path, "python", 60)
    assert "." in calls[0] and "-r" not in calls[0]


def test_python_echec_pip_ne_lance_pas_les_tests(monkeypatch, tmp_path):
    calls = _capture(monkeypatch, [CmdResult(1, "", "no matching distribution")])
    result = tests_runner.run_tests(tmp_path, "python", 60)
    assert not result.ok
    assert "NON lancés" in result.stderr and len(calls) == 1


def test_python_dependances_a_jour_pas_de_reinstallation(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "requirements.txt").write_text("requests\n", encoding="utf-8")
    calls = _capture(monkeypatch)
    tests_runner.run_tests(tmp_path, "python", 60)
    assert len(calls) == 2
    (tmp_path / ".venv" / "site").mkdir(parents=True)  # ce que pip aurait créé
    calls.clear()
    tests_runner.run_tests(tmp_path, "python", 60)
    assert len(calls) == 1 and calls[0][1] == "-c"
    (tmp_path / "requirements.txt").write_text("requests\nflask\n", encoding="utf-8")
    calls.clear()
    tests_runner.run_tests(tmp_path, "python", 60)
    assert len(calls) == 2


def test_python_declare_dans_agent_et_controle_outils():
    assert "python3" in agent_server.ALLOWED_COMMANDS
    assert config_check._TOOLS_BY_REPO_TYPE["python"] == ("python3",)


def test_pypi_dans_les_listes_blanches_du_proxy():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "docker" / "egress-proxy"
    for name in ("allowlist.txt", "allowlist-agent.txt"):
        lines = (root / name).read_text(encoding="utf-8").splitlines()
        assert "pypi.org" in lines and "files.pythonhosted.org" in lines, name
