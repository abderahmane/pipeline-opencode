import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from opencode_pipeline.operational_limits import DEFAULTS, parse, validate
from scripts import v2_actions

ROOT = Path(__file__).resolve().parents[1]


def test_registry_and_example_cover_all_configured_python_keys():
    assert json.loads((ROOT / 'config/c15-limits.example.json').read_text()) == DEFAULTS
    used = set()
    for folder in ('opencode_pipeline', 'scripts'):
        for p in (ROOT / folder).glob('*.py'):
            tree = ast.parse(p.read_text())
            for n in ast.walk(tree):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == 'setting' and n.args and isinstance(n.args[0], ast.Constant):
                    key = n.args[0].value
                    if key in DEFAULTS:
                        used.add(key)
    assert set(DEFAULTS) - used == {k for k in DEFAULTS if k.startswith('log_viewer.')}


@pytest.mark.parametrize('raw', [
    '{"unexpected":1}', '{"v2_test_sandbox.max_test_timeout":true}',
    '{"v2_test_sandbox.max_test_timeout":0}', '{"v2_test_sandbox.max_test_timeout":-1}',
    '{"v2_test_sandbox.max_test_timeout":"900"}', '{"v2_test_sandbox.max_test_timeout":1.5}',
    '{"v2_test_sandbox.max_test_timeout":9007199254740992}',
    '{"v2_test_sandbox.max_test_timeout":1,"v2_test_sandbox.max_test_timeout":2}',
    '[]',
])
def test_invalid_policy(raw):
    with pytest.raises(ValueError):
        parse(raw)


def test_default_300_remains(monkeypatch):
    monkeypatch.delenv('OPENCODE_LIMITS_JSON', raising=False)
    assert validate()['v2_test_sandbox.max_test_timeout'] == 300


def test_config_propagates_to_fresh_host_worker():
    raw = json.dumps({'v2_test_sandbox.max_test_timeout': 900, 'v2_confinement.memory': 2 * 1024**3,
                      'v2_confinement.nofile': 2048})
    worker = """
from opencode_pipeline.v2_test_sandbox import valid_test_timeout
from opencode_pipeline.v2_confinement import AgentProfile, docker_args
from scripts.v2_actions import preflight_limits, clean_env
assert valid_test_timeout(900) and not valid_test_timeout(901)
assert preflight_limits({'V2_TEST_TIMEOUT':'900'}) == (12, 180, 900, 1)
p=AgentProfile('sha256:'+'1'*64,'network','volume')
args=docker_args(p)
assert args[args.index('--memory')+1]=='2147483648'
assert 'nofile=2048:2048' in args
assert 'OPENCODE_LIMITS_JSON' in clean_env()
assert '--cap-drop' in args and '--read-only' in args
"""
    subprocess.run([sys.executable, '-c', worker], cwd=ROOT,
                   env={**os.environ, 'OPENCODE_LIMITS_JSON': raw}, check=True)


@pytest.mark.parametrize('env', [
    {'V2_MAX_CALLS': '0'}, {'V2_SECONDS': '-1'}, {'V2_MAX_CORRECTIONS': '12'},
    {'V2_REVIEW_SECONDS': 'NaN'}, {'ECC_REVIEW_FIX_MAX_ATTEMPTS': '-1'},
])
def test_budget_validation_before_live(env):
    with pytest.raises(ValueError, match='invalid-live-budget'):
        v2_actions.preflight_limits(env)


def test_inconsistent_resource_config(monkeypatch):
    monkeypatch.setenv('OPENCODE_LIMITS_JSON', '{"v2_confinement.memory": 17179869184}')
    with pytest.raises(ValueError, match='inconsistent-container-limits'):
        validate()
