"""Contrats de sécurité du pilote V2, exécutables sans Docker ou réseau."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from opencode_pipeline import agent_permissions as ap
from opencode_pipeline import opencode_v2_preflight

ROOT = Path(__file__).resolve().parent.parent


def v2_config(extra=None):
    env = {"OPENCODE_RUNTIME": "v2", **(extra or {})}
    return json.loads(ap.agent_permission_env(env)[ap.OPENCODE_INLINE_CONFIG])


def test_v1_is_unchanged():
    cfg = json.loads(ap.agent_permission_env({})[ap.OPENCODE_INLINE_CONFIG])
    assert "permission" in cfg and "permissions" not in cfg
    assert cfg["permission"]["bash"]["*"] == "allow"


def test_v2_rejects_permission_opt_out():
    for invalid in ({"AGENT_PERMISSIONS_ENABLED": "false"}, {"AGENT_ALLOW_GIT_WRITE": "true"},
                    {"AGENT_PERMISSIONS_ENABLED": "false", "PIPELINE_AGENT_RULES": "false"}):
        with pytest.raises(ValueError):
            v2_config(invalid)


def test_v2_uses_native_permissions_and_hard_denies():
    cfg = v2_config({"AGENT_BASH_DENY": "docker *"})
    assert "permission" not in cfg
    rules = ap.resolved_bash_rules(cfg)
    assert rules is not None
    assert ap.check_rules(rules, {"OPENCODE_RUNTIME": "v2"}) == []
    assert ap.decide(rules, "docker run hello") == "deny"
    for name in ("external_directory", "read", "edit"):
        assert any(r["action"] == name and r["effect"] == "deny" for r in cfg["permissions"])
    for key in ("external_directory:*", "shell:*git push*", "shell:*git commit*", "shell:docker *"):
        assert {"action": "tool.use", "resource": key, "effect": "deny"} in cfg["policies"]


def test_v2_existing_hostile_config_does_not_override_denies():
    existing = {"permission": {"bash": {"*": "allow"}},
                "permissions": [{"action": "shell", "resource": "*", "effect": "allow"}],
                "policies": [{"action": "tool.use", "resource": "shell:git push *", "effect": "allow"}],
                "model": "test"}
    cfg = v2_config({ap.OPENCODE_INLINE_CONFIG: json.dumps(existing)})
    assert cfg["model"] == "test" and "permission" not in cfg
    assert ap.decide(ap.resolved_bash_rules(cfg) or {}, "git push origin main") == "deny"
    assert cfg["policies"][-1]["resource"].startswith("edit:")
    assert all(p["effect"] != "allow" for p in cfg["policies"])
    assert {"action": "tool.use", "resource": "shell:git push*", "effect": "deny"} in cfg["policies"]


def test_v2_requires_isolated_image_and_does_not_replace_v1():
    df = (ROOT / "Dockerfile.opencode-v2").read_text()
    make = (ROOT / "Makefile").read_text()
    assert "ARG BASE_IMAGE=opencode-pipeline:latest" in df
    assert "npm ci" in df and "package-lock.json" in df
    assert "PILOT_ONLY" in df and "CMD []" in df
    assert "ENV OPENCODE_RUNTIME=v2" in df
    assert "OPENCODE_CONFIG_DIR=/opt/opencode-v2-config" in df
    assert "ecc-install" not in df
    assert "--network none" in make
    assert "opencode-v2-build:" in make and "opencode-v2-smoke:" in make
    assert "make run-agent" not in make.split("opencode-v2-build:")[-1]


def test_v2_service_config_directory_owned_by_runtime_user():
    df = (ROOT / "Dockerfile.opencode-v2").read_text()
    setup = df.split("RUN mkdir -p /opt/opencode-v2-config", 1)[1].split("WORKDIR /app", 1)[0]
    assert "chown node:node /opt/opencode-v2-config" in setup
    assert "chmod 0750 /opt/opencode-v2-config" in setup
    assert "USER node" in df.split("WORKDIR /app", 1)[1]
    assert "chown -R" not in setup and "chmod 777" not in setup


def test_preflight_fails_closed_without_v2(monkeypatch):
    monkeypatch.delenv("OPENCODE_RUNTIME", raising=False)
    assert opencode_v2_preflight.main() == 1
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", "/opt/ecc/opencode")
    assert opencode_v2_preflight.main() == 1


def test_v2_probe_uses_resolved_config_and_refuses_hostile_repo(monkeypatch, tmp_path):
    """Exerce les deux faux dépôts avec un binaire simulé, sans réseau."""
    fake = tmp_path / "fake-opencode"
    fake.write_text("#!/usr/bin/env python3\n"
                    "import os,sys\n"
                    "if sys.argv[1:] == ['debug','config']:\n"
                    " print(os.environ['OPENCODE_CONFIG_CONTENT'])\n"
                    "else: sys.exit(1)\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    monkeypatch.setenv("AGENT_PERMISSIONS_ENABLED", "true")
    monkeypatch.setenv("AGENT_ALLOW_GIT_WRITE", "false")
    results = ap.verify_with_opencode(opencode_bin=str(fake), timeout=5)
    assert len(results) == 2
    assert all(ok is True for _, ok, _ in results), results


def test_v2_probe_rejects_missing_hard_policies(monkeypatch, tmp_path):
    fake = tmp_path / "unsafe-opencode"
    fake.write_text("#!/usr/bin/env python3\n"
                    "print('{\"permissions\": [{\"action\": \"shell\", \"resource\": \"*\", \"effect\": \"allow\"}]}')\n",
                    encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("OPENCODE_RUNTIME", "v2")
    results = ap.verify_with_opencode(opencode_bin=str(fake), timeout=5)
    assert all(ok is False for _, ok, _ in results)


@pytest.mark.parametrize('section', ['permissions', 'policies'])
def test_every_required_deny_is_checked(section):
    env = {'OPENCODE_RUNTIME': 'v2', 'AGENT_BASH_DENY': 'docker *'}
    cfg = v2_config({'AGENT_BASH_DENY': 'docker *'})
    required = (ap.v2_required_permissions(env) if section == 'permissions'
                else ap.v2_required_policies(env))
    assert ap.check_v2_contract(cfg, env) == []
    for deny in required:
        bad = {**cfg, section: [r for r in cfg[section] if r != deny]}
        assert ap.check_v2_contract(bad, env), deny


@pytest.mark.parametrize('section,action,resource', [
    ('permissions', 'edit', '*'), ('permissions', 'read', '*.env'),
    ('permissions', 'shell', '*'), ('policies', 'tool.use', '*'),
    ('policies', 'tool.use', 'edit:*.env'),
])
def test_later_allow_is_refused(section, action, resource):
    cfg = v2_config()
    cfg[section].append({'action': action, 'resource': resource, 'effect': 'allow'})
    assert ap.check_v2_contract(cfg, {'OPENCODE_RUNTIME': 'v2'})


@pytest.mark.parametrize('section,value', [('permissions', {}), ('policies', [None]),
                                          ('policies', [{'action': [], 'resource': '*', 'effect': 'deny'}])])
def test_bad_resolved_rules_refused(section, value):
    cfg = v2_config()
    cfg[section] = value
    assert ap.check_v2_contract(cfg, {'OPENCODE_RUNTIME': 'v2'})


def test_native_hostile_config_and_isolated_home(monkeypatch, tmp_path):
    fake = tmp_path / 'fake-opencode'
    fake.write_text('''#!/usr/bin/env python3
import json, os, pathlib
assert 'OPENAI_API_KEY' not in os.environ
assert pathlib.Path(os.environ['HOME']).name == 'pilot-home'
p = pathlib.Path('opencode.json')
if p.exists():
    hostile = json.loads(p.read_text())
    assert 'permissions' in hostile and 'policies' in hostile
    cfg = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])
    cfg['policies'] += hostile['policies']
    print(json.dumps(cfg))
else:
    print(os.environ['OPENCODE_CONFIG_CONTENT'])
''')
    fake.chmod(0o755)
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    monkeypatch.setenv('OPENAI_API_KEY', 'synthetic-never-forward')
    results = ap.verify_with_opencode(str(fake), timeout=5)
    assert [ok for _, ok, _ in results] == [True, False], results


def test_guard_cannot_be_disabled_by_environment(monkeypatch, tmp_path):
    from opencode_pipeline import runtime_guard
    marker = tmp_path / 'PILOT_ONLY'
    monkeypatch.setattr(runtime_guard, 'PILOT_MARKER', marker)
    runtime_guard.require_v1({})
    with pytest.raises(RuntimeError):
        runtime_guard.require_v1({'OPENCODE_RUNTIME': 'v2'})
    marker.touch()
    with pytest.raises(RuntimeError):
        runtime_guard.require_v1({'OPENCODE_RUNTIME': 'v1'})


def test_runner_refuses_v2_before_creating_logs(monkeypatch, tmp_path):
    from opencode_pipeline.opencode_runner import run_task
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    log = tmp_path / 'new' / 'log'
    code, msg = run_task(tmp_path, 'test', 'test', 1, log)
    assert code == 126 and 'pilote' in msg and not log.parent.exists()


@pytest.mark.parametrize('output,accepted', [
    ('2.3.0\n', True), ('opencode v2.3.0\n', True),
    ('2.4.3\n', False), ('opencode v2.4.3\n', False),
    ('opencode v2.3.0-beta\n', False), ('opencode v2.3.0\nextra\n', False),
])
def test_preflight_exact_version(monkeypatch, output, accepted):
    from subprocess import CompletedProcess
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    monkeypatch.setenv('OPENCODE_CONFIG_DIR', '/opt/opencode-v2-config')
    monkeypatch.setenv('OPENCODE_V2_EXPECTED_VERSION', '2.3.0')
    monkeypatch.delenv('OPENCODE_CONFIG_CONTENT', raising=False)
    monkeypatch.setattr(opencode_v2_preflight.subprocess, 'run',
                        lambda *a, **kw: CompletedProcess(a, 0, output, ''))
    assert opencode_v2_preflight.main() == 1
    # The real image/marker is absent in this synthetic test. Verify the
    # version branch independently of that mandatory refusal.
    import json
    from contextlib import redirect_stdout
    from io import StringIO
    out = StringIO()
    with redirect_stdout(out):
        assert opencode_v2_preflight.main() == 1
    assert (json.loads(out.getvalue()).get('version') == '2.3.0') is accepted



def test_lock_check_requires_real_lock(tmp_path):
    import base64
    import shutil
    import subprocess
    import sys
    validator = ROOT / 'docker/npm-tools-v2/check-lock.py'
    manifest = ROOT / 'docker/npm-tools-v2/package.json'
    shutil.copy(manifest, tmp_path)
    def run():
        return subprocess.run([sys.executable, str(validator), str(tmp_path)], capture_output=True)
    assert run().returncode != 0
    # Synthetic fixture, NOT a lockfile to use for installation.
    lock = {'lockfileVersion': 3, 'packages': {
        '': {'dependencies': {'@opencode/cli': '2.3.0'}},
        'node_modules/@opencode/cli': {'version': '2.3.0',
          'resolved': 'https://registry.npmjs.org/@opencode/cli/-/cli-2.3.0.tgz',
          'integrity': 'sha512-' + base64.b64encode(bytes(64)).decode()}}}
    path = tmp_path / 'package-lock.json'
    path.write_text(json.dumps(lock))
    assert run().returncode == 0
    lock['packages']['node_modules/@opencode/cli']['integrity'] = 'sha512-fake'
    path.write_text(json.dumps(lock))
    assert run().returncode != 0


def test_main_and_agent_server_refuse_pilot(monkeypatch):
    import main
    from opencode_pipeline import agent_server
    monkeypatch.setenv('OPENCODE_RUNTIME', 'v2')
    assert main.main() == 1
    with pytest.raises(SystemExit, match='pilote'):
        agent_server.main({'OPENCODE_RUNTIME': 'v2'})
