"""Semgrep + Trivy : analyse des sorties, périmètre, échec fermé, porte (scan -> correction -> tests -> rescan)."""
from __future__ import annotations

import json
import subprocess

from opencode_pipeline import agent_server
from opencode_pipeline import autocorrect as ac
from opencode_pipeline import config as cfg
from opencode_pipeline import config_check
from opencode_pipeline import security_scan as sec
from opencode_pipeline.git_ops import CmdResult

TOKEN = "t" * 32
ENV = {"SCANNER_RUNNER_TOKEN": TOKEN}


def make_config(tmp_path, **over):
    config = cfg.Config(data_dir=tmp_path)
    config.semgrep_enabled = True
    config.trivy_enabled = False
    config.scanner_runner_url = "http://scanner:8765"
    config.security_scan_scope = "changed"
    config.security_fix_max_attempts = 1
    config.security_scan_blocking = True
    for k, v in over.items():
        setattr(config, k, v)
    return config


def semgrep_out(*items):
    return json.dumps({"results": [
        {"check_id": rule, "path": path, "start": {"line": line}, "extra": {"severity": sev, "message": msg}}
        for rule, path, line, sev, msg in items], "errors": []})


def trivy_out(*results):
    return json.dumps({"Results": list(results)}) if results else json.dumps({"SchemaVersion": 2})


VULN = {"Target": "package-lock.json", "Vulnerabilities": [
    {"VulnerabilityID": "CVE-2025-1", "PkgName": "lodash", "InstalledVersion": "4.0.0", "FixedVersion": "4.17.21",
     "Severity": "HIGH", "Title": "Prototype pollution"}]}
OLD_VULN = {"Target": "yarn.lock", "Vulnerabilities": [
    {"VulnerabilityID": "CVE-2020-9", "PkgName": "x", "InstalledVersion": "1", "Severity": "CRITICAL"}]}
MISCONF = {"Target": "Dockerfile", "Misconfigurations": [
    {"ID": "DS002", "Title": "Image user should not be root", "Severity": "HIGH", "CauseMetadata": {"StartLine": 3}}]}


class Runner:
    """Faux run_remote : réponses scriptées par outil, journal des appels."""

    def __init__(self, semgrep=None, trivy=None, raises=None, code=0):
        self.semgrep, self.trivy, self.raises, self.code, self.calls = semgrep or [], trivy or [], raises, code, []

    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), kw))
        if self.raises:
            raise self.raises
        queue = self.semgrep if cmd[0] == "semgrep" else self.trivy
        out = queue.pop(0) if len(queue) > 1 else queue[0]
        return subprocess.CompletedProcess(cmd, self.code, out, "")


def touch(tmp_path, *names):
    for n in names:
        p = tmp_path / n
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")


# --- analyse ---------------------------------------------------------------------------------------------------
def test_parse_semgrep():
    got = sec.parse_semgrep(semgrep_out(("js.sqli", "./src/a.js", 12, "ERROR", "SQL  injection\nici")))
    assert got == [sec.Finding("semgrep", "js.sqli", "ERROR", "src/a.js", 12, "SQL injection ici")]


def test_parse_semgrep_invalid():
    for bad in ("", "[]", "{}", "{\"results\": 3}"):
        try:
            sec.parse_semgrep(bad)
        except sec.ScanError:
            continue
        raise AssertionError(f"accepté : {bad!r}")


def test_parse_trivy_vuln_and_misconfig():
    got = sec.parse_trivy(trivy_out(VULN, MISCONF))
    assert [(f.rule, f.severity, f.path, f.line) for f in got] == [
        ("CVE-2025-1", "HIGH", "package-lock.json", 0), ("DS002", "HIGH", "Dockerfile", 3)]
    assert "lodash 4.0.0" in got[0].message and "4.17.21" in got[0].message
    assert sec.parse_trivy(trivy_out()) == []


def test_parse_trivy_truncated_is_error():
    try:
        sec.parse_trivy('{"Results": [{"Target": "a"')
    except sec.ScanError as exc:
        assert "illisible" in str(exc)
    else:
        raise AssertionError("JSON tronqué accepté")


# --- commandes -------------------------------------------------------------------------------------------------
def test_semgrep_command_flags(tmp_path):
    cmd = sec.semgrep_command(make_config(tmp_path, semgrep_config="p/default,p/owasp-top-ten"), ["src/a.js"])
    assert cmd[:3] == ["semgrep", "scan", "--json"]
    assert "--disable-nosem" in cmd and "--metrics=off" in cmd and "--disable-version-check" in cmd
    assert cmd.count("--config") == 2 and cmd[-2:] == ["--", "src/a.js"]


def test_trivy_command_flags(tmp_path):
    cmd = sec.trivy_command(make_config(tmp_path, trivy_enabled=True))
    assert cmd[:3] == ["trivy", "fs", "--format"] and cmd[-1] == "."
    assert cmd[cmd.index("--scanners") + 1] == "vuln,misconfig"      # pas de secret : gitleaks s'en charge
    assert cmd[cmd.index("--severity") + 1] == "HIGH,CRITICAL" and "--ignore-unfixed" in cmd


def test_config_values_are_validated(tmp_path):
    for field, value in (("semgrep_config", "--config=evil"), ("semgrep_config", "p/a b"), ("semgrep_config", " , ")):
        try:
            sec.semgrep_configs(make_config(tmp_path, **{field: value}))
        except sec.ScanError:
            continue
        raise AssertionError(value)
    problems = sec.validate_config(make_config(tmp_path, trivy_enabled=True, trivy_severity="HIGH,URGENT",
                                               security_scan_scope="x"), ENV)
    assert any("TRIVY_SEVERITY" in p for p in problems) and any("SECURITY_SCAN_SCOPE" in p for p in problems)


def test_validate_config_needs_url_and_token(tmp_path):
    assert sec.validate_config(make_config(tmp_path, semgrep_enabled=False), {}) == []
    problems = sec.validate_config(make_config(tmp_path, scanner_runner_url=""), {"SCANNER_RUNNER_TOKEN": "court"})
    assert any("SCANNER_RUNNER_URL" in p for p in problems) and any("trop court" in p for p in problems)
    assert sec.validate_config(make_config(tmp_path), ENV) == []


# --- périmètre et filtres --------------------------------------------------------------------------------------
def test_scope_changed_keeps_only_modified_files(tmp_path):
    touch(tmp_path, "src/a.js")
    runner = Runner(semgrep=[semgrep_out(("r1", "src/a.js", 3, "ERROR", "m"), ("r2", "src/old.js", 9, "ERROR", "ancien"),
                                         ("r3", "src/a.js", 5, "WARNING", "avertissement"))])
    rep = sec.run_scan(make_config(tmp_path), tmp_path, changed=["src/a.js"], runner=runner, environ=ENV)
    assert [f.rule for f in rep.findings] == ["r1"]      # ancien fichier et WARNING exclus
    assert runner.calls[0][0][-2:] == ["--", "src/a.js"]
    assert runner.calls[0][1]["environ"] == {"AGENT_RUNNER_URL": "http://scanner:8765", "AGENT_RUNNER_TOKEN": TOKEN}


def test_scope_all_scans_everything(tmp_path):
    runner = Runner(semgrep=[semgrep_out(("r2", "src/old.js", 9, "ERROR", "ancien"))])
    rep = sec.run_scan(make_config(tmp_path, security_scan_scope="all"), tmp_path, changed=["a"], runner=runner, environ=ENV)
    assert [f.rule for f in rep.findings] == ["r2"] and runner.calls[0][0][-1] == "."


def test_deleted_files_are_not_scanned_and_empty_change_skips_semgrep(tmp_path):
    runner = Runner(semgrep=[semgrep_out()])
    rep = sec.run_scan(make_config(tmp_path), tmp_path, changed=["gone.js"], runner=runner, environ=ENV)
    assert runner.calls == [] and rep.findings == [] and rep.errors == []


def test_unknown_change_set_scans_whole_repo(tmp_path):
    runner = Runner(semgrep=[semgrep_out(("r", "a.js", 1, "ERROR", "m"))])
    rep = sec.run_scan(make_config(tmp_path), tmp_path, changed=None, runner=runner, environ=ENV)
    assert len(rep.findings) == 1 and runner.calls[0][0][-1] == "."


def test_trivy_filters_unchanged_lockfile(tmp_path):
    runner = Runner(trivy=[trivy_out(VULN, OLD_VULN, MISCONF)])
    rep = sec.run_scan(make_config(tmp_path, semgrep_enabled=False, trivy_enabled=True), tmp_path,
                       changed=["package-lock.json", "package.json"], runner=runner, environ=ENV)
    assert [f.rule for f in rep.findings] == ["CVE-2025-1"]      # yarn.lock et Dockerfile inchangés : ignorés


def test_tool_config_change_is_blocking(tmp_path):
    touch(tmp_path, "a.js")
    runner = Runner(semgrep=[semgrep_out()])
    for name in (".semgrepignore", ".trivyignore", ".trivyignore.yaml", "trivy.yaml", "sub/.semgrep.yml", ".semgrep/r.yml"):
        rep = sec.run_scan(make_config(tmp_path), tmp_path, changed=["a.js", name], runner=runner, environ=ENV)
        assert [f.rule for f in rep.findings] == ["config-outil-securite-modifiee"], name
    rep = sec.run_scan(make_config(tmp_path), tmp_path, changed=["a.js", "semgrep-notes.md"], runner=runner, environ=ENV)
    assert rep.findings == []


# --- échecs d'outil --------------------------------------------------------------------------------------------
def test_tool_failures_become_errors(tmp_path):
    touch(tmp_path, "a.js")
    cases = [
        Runner(semgrep=[semgrep_out()], raises=subprocess.TimeoutExpired(["semgrep"], 5)),
        Runner(semgrep=[semgrep_out()], raises=OSError("service agent : HTTP 401")),
        Runner(semgrep=[semgrep_out()], raises=FileNotFoundError("semgrep")),
        Runner(semgrep=[semgrep_out()], code=2),
        Runner(semgrep=["pas du json"]),
    ]
    for runner in cases:
        rep = sec.run_scan(make_config(tmp_path), tmp_path, changed=["a.js"], runner=runner, environ=ENV)
        assert rep.findings == [] and len(rep.errors) == 1 and rep.errors[0].startswith("Semgrep")


def test_blocking_depends_on_strict(tmp_path):
    rep = sec.ScanReport(errors=["Semgrep : boom"])
    assert sec.blocking(rep, True) and not sec.blocking(rep, False)
    assert sec.blocking(sec.ScanReport(findings=[sec.Finding("trivy", "x", "HIGH", "a", 0, "m")]), False)


# --- porte -----------------------------------------------------------------------------------------------------
class Agent:
    def __init__(self, code=0):
        self.calls, self.code = [], code

    def __call__(self, repo_dir, prompt, model, timeout, log_file, **kw):
        self.calls.append(prompt)
        return self.code, "ok"


def run_gate(tmp_path, runner, agent=None, retest=None, **over):
    touch(tmp_path, "src/a.js")
    config = make_config(tmp_path, **over)
    return sec.run_gate(
        config, "app", tmp_path, run_agent=agent or Agent(), snapshot_tree=lambda _d: "t1", base_tree="t0",
        retest=retest or (lambda: ac.AutocorrectOutcome(CmdResult(0, "", ""), 0, ())), runner=runner, environ=ENV)


def patched(monkeypatch):
    monkeypatch.setattr(sec, "changed_paths", lambda *_a, **_k: ["src/a.js"])


def test_gate_clean_scan_passes_without_agent(tmp_path, monkeypatch):
    patched(monkeypatch)
    agent = Agent()
    out = run_gate(tmp_path, Runner(semgrep=[semgrep_out()]), agent)
    assert out.ok and out.attempts == 0 and agent.calls == []


def test_gate_fixes_then_rescans(tmp_path, monkeypatch):
    patched(monkeypatch)
    runner = Runner(semgrep=[semgrep_out(("js.eval", "src/a.js", 4, "ERROR", "eval dangereux")), semgrep_out()])
    agent, retests = Agent(), []
    out = run_gate(tmp_path, runner, agent,
                   retest=lambda: retests.append(1) or ac.AutocorrectOutcome(CmdResult(0, "", ""), 2, ()))
    assert out.ok and out.attempts == 1 and retests == [1] and out.outcome is not None and out.outcome.attempts == 2
    assert "js.eval" in agent.calls[0] and "src/a.js:4" in agent.calls[0] and "nosem" in agent.calls[0]


def test_gate_refuses_when_findings_remain(tmp_path, monkeypatch):
    patched(monkeypatch)
    runner = Runner(semgrep=[semgrep_out(("js.eval", "src/a.js", 4, "ERROR", "eval"))])
    out = run_gate(tmp_path, runner)
    assert not out.ok and out.attempts == 1 and "1 constat" in out.reason
    assert "non validés" in sec.report_note("app", out) and "`src/a.js:4`" in sec.report_note("app", out)


def test_gate_zero_fix_attempts_refuses_directly(tmp_path, monkeypatch):
    patched(monkeypatch)
    agent = Agent()
    out = run_gate(tmp_path, Runner(semgrep=[semgrep_out(("r", "src/a.js", 1, "ERROR", "m"))]), agent,
                   security_fix_max_attempts=0)
    assert not out.ok and out.attempts == 0 and agent.calls == []


def test_gate_tests_fail_after_fix(tmp_path, monkeypatch):
    patched(monkeypatch)
    runner = Runner(semgrep=[semgrep_out(("r", "src/a.js", 1, "ERROR", "m")), semgrep_out()])
    out = run_gate(tmp_path, runner, retest=lambda: ac.AutocorrectOutcome(CmdResult(1, "", "boom"), 0, ()))
    assert not out.ok and "tests échouent" in out.reason


def test_gate_fail_closed_on_tool_error_without_calling_agent(tmp_path, monkeypatch):
    patched(monkeypatch)
    agent = Agent()
    out = run_gate(tmp_path, Runner(semgrep=[semgrep_out()], raises=OSError("injoignable")), agent)
    assert not out.ok and "échec fermé" in out.reason and agent.calls == []
    assert "injoignable" in sec.report_note("app", out)


def test_gate_non_blocking_mode_warns_only(tmp_path, monkeypatch):
    patched(monkeypatch)
    out = run_gate(tmp_path, Runner(semgrep=[semgrep_out()], raises=OSError("injoignable")),
                   security_scan_blocking=False)
    assert out.ok and out.report.errors


def test_gate_invalid_config_refuses(tmp_path, monkeypatch):
    patched(monkeypatch)
    out = run_gate(tmp_path, Runner(semgrep=[semgrep_out()]), scanner_runner_url="")
    assert not out.ok and "SCANNER_RUNNER_URL" in out.reason


def test_gate_both_tools(tmp_path, monkeypatch):
    patched(monkeypatch)
    monkeypatch.setattr(sec, "changed_paths", lambda *_a, **_k: ["src/a.js", "package-lock.json"])
    runner = Runner(semgrep=[semgrep_out()], trivy=[trivy_out(VULN)])
    out = run_gate(tmp_path, runner, trivy_enabled=True, security_fix_max_attempts=0)
    assert not out.ok and [f.rule for f in out.report.findings] == ["CVE-2025-1"]
    assert {c[0][0] for c in runner.calls} == {"semgrep", "trivy"}


# --- service scanner et vérification de configuration ----------------------------------------------------------
def test_scanner_role_allows_only_semgrep_and_trivy():
    assert agent_server.allowed_commands({"AGENT_ROLE": "scanner"}) == frozenset({"semgrep", "trivy"})
    default = agent_server.allowed_commands({})
    assert "opencode" in default and "semgrep" not in default and "trivy" not in default


def test_scanner_token_is_never_forwarded_or_trusted():
    from opencode_pipeline import agent_runner, hardening
    assert agent_runner.is_denied_env("SCANNER_RUNNER_TOKEN") and agent_runner.is_denied_env("SCANNER_RUNNER_URL")
    assert "SCANNER_RUNNER_TOKEN" in hardening.INTERNAL_SECRET_ENV_VARS
    assert agent_server.present_secrets({"SCANNER_RUNNER_TOKEN": TOKEN}) == ["SCANNER_RUNNER_TOKEN"]


def healthy(**over):
    info = {"ok": True, "tools": {"semgrep": True, "trivy": True}, "secrets": [],
            "commands": ["semgrep", "trivy"]}
    info.update(over)
    return lambda: info


def test_check_scanner(tmp_path):
    off = config_check.check_scanner(make_config(tmp_path, semgrep_enabled=False))
    assert off[0].ok and not off[0].critical
    config = make_config(tmp_path, trivy_enabled=True)
    assert config_check.check_scanner(config, ENV, healthy())[0].ok
    bad = config_check.check_scanner(config, ENV, healthy(tools={"semgrep": True, "trivy": False}))[0]
    assert not bad.ok and "trivy" in bad.detail
    assert not config_check.check_scanner(config, ENV, healthy(commands=["opencode", "npm"]))[0].ok
    assert not config_check.check_scanner(config, ENV, healthy(secrets=["GITLAB_TOKEN"]))[0].ok
    assert not config_check.check_scanner(config, {}, healthy())[0].ok

    def boom():
        raise OSError("refusé")
    assert "injoignable" in config_check.check_scanner(config, ENV, boom)[0].detail
