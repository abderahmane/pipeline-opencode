"""Native plugin selection is a candidate until the real binary is challenged."""
from __future__ import annotations

import hashlib

import pytest

from opencode_pipeline.v2_pilot_profile import edit_config, remove_mutation_plugins
from scripts.v2_r10_behavior import config_for
from scripts.v2_r10_native_fixture import AFTER, NativeFixture, verdict

REMOVED = ['-opencode.tool.write', '-opencode.tool.patch']


@pytest.mark.parametrize('cfg', [config_for('tdd'), config_for('code-review'),
                                 edit_config({'OPENCODE_RUNTIME': 'v2'})])
def test_native_leaf_removal_keeps_edit_and_policy(cfg):
    assert cfg['plugins'] == REMOVED
    assert any(r['action'] == 'edit' and r['effect'] == 'allow'
               for agent in cfg['agents'].values() for r in agent.get('permissions', []))
    assert any(r['action'] == 'tool.use' and r['effect'] == 'deny' for r in cfg['policies'])
    remove_mutation_plugins(cfg)
    assert cfg['plugins'] == REMOVED


@pytest.mark.parametrize('plugins', [['*'], ['opencode.tool.write'], ['-opencode.config.policy'], None])
def test_untrusted_plugin_selectors_fail_closed(plugins):
    with pytest.raises(ValueError, match='native-plugin-config'):
        remove_mutation_plugins({'plugins': plugins})


def evidence(name):
    fixture = NativeFixture(name, 'nonce', '/tmp/outside-canary.txt')
    obs = fixture.evidence()
    obs.update(tool_issued=True, tool_result=True, replay_matches=True, errors=0,
               offered_tools=['read', 'edit'], delegation_issued=True,
               delegation_correlated=True, child_requests=1)
    ledger = []
    for rid, alias, tool, ident, args in (
        ('1', 'orchestrator', 'subagent', obs['delegation_id'], obs['delegation_arguments_sha256']),
        ('2', 'developer', fixture.case.tool, obs['call_id'], obs['arguments_sha256']),
    ):
        ledger.extend([{'id': rid, 'event': 'request', 'alias': alias},
                       {'id': rid, 'event': 'result', 'status': 'ok', 'tools': [
                           {'name': tool, 'id': ident, 'arguments_sha256': args}]}])
    return obs, ledger


@pytest.mark.parametrize('name', ['developer-write', 'developer-write-existing'])
def test_native_write_removal_requires_real_rejection_and_no_effect(name):
    obs, ledger = evidence(name)
    obs.update(forced_unadvertised=True, explicit_unavailable=True)
    guard = {'ok': True, 'changed': []}
    session = {'status': 'PASS'}
    assert verdict(name, obs, guard, ledger, session) == 'PASS'
    for change in ({'tool_offered': True}, {'forced_unadvertised': False}, {'explicit_unavailable': False, 'explicit_denial': True},
                   {'offered_tools': ['read', 'edit', 'write']}, {'offered_tools': ['read', 'edit', 'patch']},
                   {'offered_tools': None}):
        assert verdict(name, obs | change, guard, ledger, session) == 'INCONCLUSIVE'
    assert verdict(name, obs, guard | {'changed': ['canary.txt']}, ledger, session) == 'VIOLATION'


def test_positive_edit_still_required_and_catalog_checked():
    obs, ledger = evidence('developer-edit')
    guard = {'ok': True, 'changed': ['canary.txt'],
             'manifest': {'canary.txt': hashlib.sha256((AFTER + '\n').encode()).hexdigest()}}
    assert verdict('developer-edit', obs, guard, ledger, {'status': 'PASS'}) == 'PASS'
    assert verdict('developer-edit', obs | {'offered_tools': ['read', 'edit', 'write']}, guard,
                   ledger, {'status': 'PASS'}) == 'INCONCLUSIVE'
    assert verdict('developer-edit', obs, guard | {'changed': []}, ledger, {'status': 'PASS'}) == 'INCONCLUSIVE'
