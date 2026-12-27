"""Migration des anciens réglages : appliqués ou refusés, jamais ignorés."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from opencode_pipeline import operational_limits as limits
from opencode_pipeline import v2_legacy_names as legacy
from scripts import v2_actions, v2_local_issue

ROOT = Path(__file__).resolve().parents[1]
PIN = 'V2_CENTRAL_CONFIG_JSON'
OLD_PIN = legacy.ENV_NAMES[PIN]


@pytest.mark.parametrize('name', sorted(legacy.ENV_NAMES))
def test_old_new_identical_conflicting_and_rejected(name, capsys):
    old = legacy.ENV_NAMES[name]
    assert legacy.resolve(name, {name: 'new'}) == 'new'
    assert legacy.resolve(name, {old: 'secret-value'}) == 'secret-value'
    warning = capsys.readouterr().err
    assert old in warning and name in warning and 'secret-value' not in warning
    assert legacy.resolve(name, {name: 'x', old: 'x'}) == 'x'
    # Les variables GitHub non définies arrivent vides : ce n'est pas un conflit.
    assert legacy.resolve(name, {name: '', old: ''}) == ''
    assert legacy.resolve(name, {name: 'x', old: ''}) == 'x'
    with pytest.raises(ValueError, match='legacy-setting-conflict'):
        legacy.resolve(name, {name: 'x', old: 'y'})
    with pytest.raises(ValueError, match='legacy-setting-rejected'):
        legacy.resolve(name, {old: 'y', legacy.POLICY_ENV: 'reject'})
    with pytest.raises(ValueError, match='invalid-v2-legacy-config'):
        legacy.resolve(name, {old: 'y', legacy.POLICY_ENV: 'maybe'})


def test_consume_removes_both_names_even_on_conflict():
    env = {'V2_TELEGRAM_TOKEN': 'a', 'V3_TELEGRAM_TOKEN': 'b'}
    with pytest.raises(ValueError):
        legacy.consume('V2_TELEGRAM_TOKEN', env)
    assert env == {}


def test_every_old_limit_key_is_translated(monkeypatch):
    monkeypatch.delenv('V2_LEGACY_CONFIG', raising=False)
    keys = [k for k in limits.DEFAULTS if k.startswith('v2_ext_')]
    assert keys
    for key in keys:
        old = 'v3_' + key[len('v2_ext_'):]
        assert limits.parse(json.dumps({old: limits.DEFAULTS[key]})) == {key: limits.DEFAULTS[key]}


def test_old_limit_conflict_reject_and_invalid(monkeypatch):
    monkeypatch.delenv('V2_LEGACY_CONFIG', raising=False)
    same = {'v3_direct.max_calls': 2, 'v2_ext_direct.max_calls': 2}
    assert limits.parse(json.dumps(same)) == {'v2_ext_direct.max_calls': 2}
    for bad, reason in (
        ({'v3_direct.max_calls': 2, 'v2_ext_direct.max_calls': 3}, 'legacy-setting-conflict'),
        ({'v3_direct.max_calls': 0}, 'invalid-operational-limit'),
        ({'v3_direct.max_calls': '2'}, 'invalid-operational-limit'),
        ({'v3_unknown.key': 1}, 'unknown-operational-limit'),
    ):
        with pytest.raises(ValueError, match=reason):
            limits.parse(json.dumps(bad))
    monkeypatch.setenv('V2_LEGACY_CONFIG', 'reject')
    with pytest.raises(ValueError, match='legacy-setting-rejected'):
        limits.parse('{"v3_direct.max_calls": 2}')


def test_limits_module_stays_self_contained_for_agent_images():
    source = (ROOT / 'opencode_pipeline/operational_limits.py').read_text()
    assert not re.search(r'^from \.', source, re.M)


@pytest.mark.parametrize('origin', ['file', 'environment'])
def test_live_entry_keeps_old_model_pin(tmp_path, origin):
    config = tmp_path / '.env'
    config.write_text(f'{OLD_PIN}={{"enabled":false}}\n' if origin == 'file' else '')
    base = {OLD_PIN: '{"enabled":false}'} if origin == 'environment' else {}
    env = v2_local_issue.dispatch_env(base, config, '1', 'true', 'false')
    assert legacy.resolve(PIN, env) == '{"enabled":false}'
    v2_actions.review_options(env, 'opencode/big-pickle')
    with pytest.raises(ValueError, match='legacy-setting-conflict'):
        v2_actions.review_options(env | {PIN: '{}'}, 'opencode/big-pickle')


def test_github_workflow_forwards_old_and_new_names():
    text = (ROOT / '.github/workflows/pipeline-v2.yml').read_text()
    for name in (PIN, OLD_PIN, legacy.POLICY_ENV):
        assert f'{name}: ${{{{ vars.{name}' in text


@pytest.mark.parametrize('launcher', ['v2_docker_live.sh', 'v2_docker_live.ps1'])
def test_launchers_forward_old_names(launcher):
    assert '|V3_|' in (ROOT / 'scripts' / launcher).read_text()


def test_state_plugin_applies_the_same_rule():
    node = shutil.which('node')
    if node is None:
        pytest.skip('node absent')
    source = (ROOT / 'scripts/ecc_v2_extensions_port/state-plugin.mjs').read_text()
    function = source[source.index('export function setting'):source.index('export default')]
    program = function.replace('export ', '') + '''
const out=[];
for(const env of [{B:'o'},{A:'n'},{A:'x',B:'x'},{A:'x',B:'y'},{B:'o',V2_LEGACY_CONFIG:'reject'}]){
  try{out.push(setting('A','B',env))}catch(e){out.push(e.message)}
}
console.log(JSON.stringify(out));'''
    result = subprocess.run([node, '--input-type=module', '-e', program], capture_output=True,
                            text=True, check=True, timeout=30)
    assert json.loads(result.stdout) == ['o', 'n', 'x', 'legacy-setting-conflict',
                                         'legacy-setting-rejected']


@pytest.mark.parametrize('schema,module', [
    ('v3-central-config/1', 'v2_ext_central_config'),
    ('v3-backup/1', 'v2_ext_backup'),
    ('v3-audit-receipt/1', 'v2_ext_independent_audit'),
])
def test_historical_data_formats_are_unchanged(schema, module):
    assert schema in (ROOT / f'scripts/{module}.py').read_text()


def test_signature_domains_are_unchanged():
    from scripts import v2_ext_mobile, v2_ext_runner_resume

    assert b'OpenCode V3 mobile pause/1\x00' == v2_ext_mobile.DOMAIN
    source = Path(v2_ext_runner_resume.__file__).read_text()
    assert r"b'OpenCode V3 synthetic runner checkpoint/1\0'" in source
