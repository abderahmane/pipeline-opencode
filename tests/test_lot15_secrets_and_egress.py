"""Lot 15 : secrets dans le diff (gitleaks) et réseau sortant filtré."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from opencode_pipeline import secret_scan as ss
from opencode_pipeline.config_check import check_egress, check_secret_scan
from opencode_pipeline.egress import maven_proxy_args, maven_settings_xml, proxy_url
from opencode_pipeline.git_ops import CmdResult

ROOT = Path(__file__).resolve().parent.parent
FINDING = {"RuleID": "gitlab-pat", "Description": "GitLab Personal Access Token", "File": "src/app.ts",
           "StartLine": 12, "Secret": "glpat-VRAIVALEUR", "Match": "token = glpat-VRAIVALEUR"}
PROXY = {"HTTPS_PROXY": "http://egress-proxy:3128", "NO_PROXY": "localhost,127.0.0.1"}


def _scan(config, exit_code, findings=None, calls=None, which="/usr/local/bin/gitleaks"):
    def fake(cmd, cwd, timeout=None, may_fail=False, env=None):
        if calls is not None:
            calls.append(cmd)
        if findings is not None:
            Path(cmd[cmd.index("--report-path") + 1]).write_text(json.dumps(findings), encoding="utf-8")
        return CmdResult(exit_code, "", "")
    with patch.object(ss, "run_cmd", side_effect=fake), patch.object(ss.shutil, "which", return_value=which):
        return ss.scan_staged_secrets(config.data_dir / "todo-backend", config)


def test_secret_blocks_the_push_and_is_never_quoted(config):
    config.secret_scan_enabled = True
    out = _scan(config, ss.EXIT_LEAKS, [FINDING])
    assert out.blocked and out.findings == 1 and out.scanned
    assert "gitlab-pat" in out.note and "src/app.ts:12" in out.note
    assert "VRAIVALEUR" not in out.note


def test_clean_diff_passes(config):
    config.secret_scan_enabled = True
    out = _scan(config, 0, [])
    assert out.scanned and not out.blocked and out.note is None


def test_repo_config_cannot_silence_gitleaks(config):
    config.secret_scan_enabled = True
    calls = []
    _scan(config, 0, [], calls=calls)
    cmd = calls[0]
    for flag in ("--staged", "--redact", "--ignore-gitleaks-allow"):
        assert flag in cmd
    repo = str(config.data_dir / "todo-backend")
    assert not cmd[cmd.index("--config") + 1].startswith(repo)
    assert not cmd[cmd.index("--gitleaks-ignore-path") + 1].startswith(repo)


def test_missing_gitleaks_fails_closed_only_when_blocking(config):
    config.secret_scan_enabled = True
    assert _scan(config, 0, which=None).blocked
    config.secret_scan_blocking = False
    out = _scan(config, 0, which=None)
    assert not out.blocked and "impossible" in out.note


def test_gitleaks_error_is_not_a_clean_scan(config):
    config.secret_scan_enabled = True
    assert _scan(config, 1).blocked


def test_disabled_scan_returns_none(config):
    config.secret_scan_enabled = False
    assert ss.scan_staged_secrets(config.data_dir / "todo-backend", config) is None


def test_check_secret_scan_is_critical_when_blocking_and_missing(config):
    config.secret_scan_enabled = True
    with patch("opencode_pipeline.config_check.shutil.which", return_value=None):
        res = check_secret_scan(config)
    assert not res[0].ok and res[0].critical


def test_maven_gets_the_proxy(tmp_path):
    assert proxy_url({"https_proxy": "http://p:3128"}) == "http://p:3128"
    xml = maven_settings_xml(PROXY["HTTPS_PROXY"], PROXY["NO_PROXY"])
    assert "<host>egress-proxy</host>" in xml and "<port>3128</port>" in xml
    assert "<nonProxyHosts>localhost|127.0.0.1</nonProxyHosts>" in xml
    assert maven_proxy_args({}, tmp_path) == []
    args = maven_proxy_args(PROXY, tmp_path)
    assert args[0] == "-gs" and Path(args[1]).is_file()


def test_check_egress_without_proxy(config):
    res = check_egress(config, {})
    assert len(res) == 1 and not res[0].ok and not res[0].critical
    config.egress_proxy_required = True
    assert check_egress(config, {})[0].critical


def test_check_egress_filtering_ok(config):
    res = check_egress(config, PROXY, direct=lambda host: False, via_proxy=lambda url, host: host == "gitlab.com")
    assert len(res) == 3 and all(r.ok for r in res)


def test_check_egress_detects_direct_internet_and_open_proxy(config):
    res = check_egress(config, PROXY, direct=lambda host: True, via_proxy=lambda url, host: True)
    assert [r.ok for r in res] == [True, False, False]


def test_check_egress_unreachable_proxy(config):
    res = check_egress(config, PROXY, direct=lambda host: False, via_proxy=lambda url, host: None)
    assert len(res) == 1 and not res[0].ok


def test_compose_isolates_the_pipeline_and_dockerfile_verifies_gitleaks():
    compose = ROOT / "docker-compose.egress.yml"
    if compose.exists():
        text = compose.read_text(encoding="utf-8")
        assert "internal: true" in text and "HTTPS_PROXY: http://egress-proxy:3128" in text
        assert (ROOT / "docker" / "egress-proxy" / "allowlist.txt").is_file()
    df = ROOT / "Dockerfile"
    if df.exists():
        text = df.read_text(encoding="utf-8")
        # Lot 92 (adaptation assumée) : le Dockerfile délègue le téléchargement à
        # docker/install_gitleaks.sh — la garde « sha256sum -c » y vit désormais
        # (vérifiée par tests/test_lot92_gitleaks_reseau.py), plus dans le Dockerfile.
        assert "ARG GITLEAKS_VERSION=" in text and "docker/install_gitleaks.sh" in text
