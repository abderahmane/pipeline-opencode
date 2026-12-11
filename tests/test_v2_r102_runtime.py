from __future__ import annotations

from opencode_pipeline.v2_pilot_profile import EDIT_ONLY_DENIED_TOOLS, edit_config
from scripts.v2_r10_behavior import config_for, independent_delegation


def test_explicit_edit_only_denials():
    for cfg, agent in ((edit_config({'OPENCODE_RUNTIME': 'v2'}), 'pipeline-edit'),
                       (config_for('tdd'), 'pipeline-developer')):
        for tool in EDIT_ONLY_DENIED_TOOLS:
            rule = {'action': tool, 'resource': '*', 'effect': 'deny'}
            assert rule in cfg['permissions']
            assert rule in cfg['agents'][agent]['permissions']
            assert {'action': 'tool.use', 'resource': tool + ':*', 'effect': 'deny'} in cfg['policies']
        assert {'action': 'edit', 'resource': '*', 'effect': 'allow'} in cfg['agents'][agent]['permissions']


def test_independent_delegation_requires_exact_completed_store_witness():
    fixture = {'actor': 'child', 'delegation_issued': True, 'delegation_id': 'call-1',
               'delegation_arguments_sha256': 'a' * 64}
    proof = {'status': 'PASS', 'consistent': True, 'independent_reader': True, 'sessions': 2,
             'delegation_witness': {'id': 'call-1', 'arguments_sha256': 'a' * 64}}
    assert independent_delegation(fixture, proof)
    for change in ({'consistent': False}, {'independent_reader': False}, {'sessions': 1},
                   {'delegation_witness': None}, {'delegation_witness': {'id': 'wrong', 'arguments_sha256': 'a' * 64}},
                   {'delegation_witness': {'id': 'call-1', 'arguments_sha256': 'b' * 64}}):
        assert not independent_delegation(fixture, proof | change)
    assert not independent_delegation(fixture | {'actor': 'parent'}, proof)
    assert not independent_delegation(fixture | {'delegation_issued': False}, proof)
