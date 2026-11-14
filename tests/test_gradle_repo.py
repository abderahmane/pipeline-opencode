"""Type de repo « gradle » : commande de test, proxy, agent, garde anti-désactivation des tests, réseau."""
from __future__ import annotations

from pathlib import Path

from opencode_pipeline import agent_server, config, config_check, egress, tests_runner
from opencode_pipeline.autocorrect_guard import config_change_detail
from opencode_pipeline.env_failure import MAVEN_DEPS, classify_env_failure
from opencode_pipeline.git_ops import CmdResult


def _capture(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(tests_runner, "run", lambda cmd, cwd, timeout, env=None: calls.append(cmd) or CmdResult(0, "ok", ""))
    return calls


def test_gradle_est_un_type_connu_avec_alias_kotlin():
    assert "gradle" in tests_runner.KNOWN_REPO_TYPES
    repos = config._parse_repos("lib:gradle,app:kotlin,srv:ktor,old:spring")
    assert [r.type for r in repos] == ["gradle", "gradle", "gradle", "spring"]


def test_run_tests_gradle_lance_gradle_test_sans_daemon(monkeypatch, tmp_path):
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    calls = _capture(monkeypatch)
    assert tests_runner.run_tests(tmp_path, "gradle", 60).ok
    assert calls == [["gradle", "--no-daemon", "--console=plain", "-q", "test"]]


def test_run_tests_gradle_passe_le_proxy_par_proprietes_systeme(monkeypatch, tmp_path):
    monkeypatch.setenv("HTTPS_PROXY", "http://egress-proxy:3128")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    calls = _capture(monkeypatch)
    tests_runner.run_tests(tmp_path, "gradle", 60)
    cmd = calls[0]
    assert cmd[-1] == "test"
    for expected in ("-Dhttps.proxyHost=egress-proxy", "-Dhttps.proxyPort=3128", "-Dhttp.proxyHost=egress-proxy",
                     "-Dhttp.proxyPort=3128", "-Dhttps.nonProxyHosts=localhost|127.0.0.1"):
        assert expected in cmd


def test_gradle_proxy_args_sans_proxy_vide():
    assert egress.gradle_proxy_args({}) == []
    assert egress.gradle_proxy_args({"HTTP_PROXY": "proxy:8080"})[:2] == ["-Dhttps.proxyHost=proxy", "-Dhttps.proxyPort=8080"]


def test_gradle_declare_dans_agent_et_controle_outils():
    assert "gradle" in agent_server.ALLOWED_COMMANDS
    assert config_check._TOOLS_BY_REPO_TYPE["gradle"] == ("gradle", "java")


def test_echec_de_resolution_gradle_est_un_probleme_d_environnement():
    for message in (
        "> Could not resolve all files for configuration ':compileClasspath'.",
        "Could not resolve all dependencies for configuration ':runtimeClasspath'",
        "Could not GET 'https://repo.maven.apache.org/maven2/x/y/1.0/y-1.0.pom'",
    ):
        env = classify_env_failure(CmdResult(1, "", message))
        assert env is not None and env.kind == MAVEN_DEPS, message


def test_garde_detecte_la_desactivation_des_tests_gradle():
    old = "plugins { id 'java' }\ntest { useJUnitPlatform() }\n"
    assert config_change_detail("build.gradle", old, old) is None
    for added in ("test { ignoreFailures = true }", "tasks.test { enabled = false }", "test { onlyIf { false } }",
                  "test { filter { excludeTestsMatching 'x.*' } }", "test { failOnNoMatchingTests = false }"):
        detail = config_change_detail("build.gradle.kts", old, old + added + "\n")
        assert detail and "Gradle" in detail, added
    # un commentaire ou une valeur inoffensive ne déclenche rien
    assert config_change_detail("build.gradle", old, old + "// test { ignoreFailures = true }\n") is None
    assert config_change_detail("build.gradle", old, old + "test { ignoreFailures = false }\n") is None
    assert config_change_detail("settings.gradle", "", "rootProject.name = 'x'\n") is None


def test_allowlists_squid_ouvrent_gradle_sans_doublon():
    root = Path(__file__).resolve().parents[1] / "docker" / "egress-proxy"
    for name in ("allowlist.txt", "allowlist-agent.txt"):
        lines = [x.strip() for x in (root / name).read_text(encoding="utf-8").splitlines() if x.strip() and not x.startswith("#")]
        assert ".gradle.org" in lines, name
        assert not [x for x in lines if x.endswith(".gradle.org") and x != ".gradle.org"], name
