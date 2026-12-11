from copy import deepcopy

import pytest

from opencode_pipeline import agent_permissions as ap
from opencode_pipeline import native_v2 as n
from opencode_pipeline.ecc_v2 import PHASES

ENV = {"OPENCODE_RUNTIME": "v2"}


def effect(rules, action, resource):
    from fnmatch import fnmatchcase
    return next((r['effect'] for r in reversed(rules) if fnmatchcase(action, r['action'])
                 and fnmatchcase(resource, r['resource'])), None)


@pytest.mark.parametrize('phase', PHASES)
def test_native_roles_and_base_contract(phase):
    cfg = n.native_config(phase, ENV)
    assert ap.check_v2_contract(cfg, ENV) == []
    assert n.check_native(cfg, cfg) == []
    agents = cfg['agents']
    assert set(agents) == {n.PARENT, n.DEVELOPER, n.AUDITOR}
    assert agents[n.PARENT]['mode'] == 'primary'
    assert agents[n.AUDITOR]['mode'] == agents[n.DEVELOPER]['mode'] == 'subagent'
    req = n.prepare_native(phase, 'tâche', ENV, staged_diff='diff')
    assert req.argv[0:4] == ('opencode', 'run', '--standalone', '--agent')
    assert '--command' not in req.argv
    assert req.child in req.argv[-1]
    for child in (n.DEVELOPER, n.AUDITOR, 'general'):
        assert effect(agents[n.PARENT]['permissions'], 'subagent', child) == ('allow' if child == req.child else 'deny')
        assert effect(cfg['policies'], 'tool.use', 'subagent:'+child) == ('allow' if child == req.child else 'deny')
    for role in (n.PARENT, n.AUDITOR):
        assert effect(agents[role]['permissions'], 'shell', 'ls') == 'deny'
        assert effect(agents[role]['permissions'], 'edit', 'file.py') == 'deny'
    for role in (n.DEVELOPER, n.AUDITOR):
        assert effect(agents[role]['permissions'], 'subagent', n.DEVELOPER) == 'deny'
    assert effect(cfg['policies'], 'provider.use', 'openai') == 'deny'
    assert effect(cfg['policies'], 'provider.use', n.PROVIDER) == 'allow'


@pytest.mark.parametrize('change', ['model','url','policy','agent','depth','request','extra_rule'])
def test_hostile_overrides(change):
    wanted = n.native_config('tdd', ENV)
    got = deepcopy(wanted)
    if change == 'model':
        got['agents'][n.DEVELOPER]['model'] = 'openai/other'
    if change == 'url':
        got['providers'][n.PROVIDER]['settings']['baseURL'] = 'http://evil'
    if change == 'policy':
        got['policies'].append({'action':'provider.use','resource':'*','effect':'allow'})
    if change == 'agent':
        del got['agents'][n.AUDITOR]
    if change == 'depth':
        got['experimental']['subagent_depth'] = 3
    if change == 'request':
        got['agents'][n.PARENT]['request'] = {'headers':{'foo':'bar'}}
    if change == 'extra_rule':
        got['agents'][n.AUDITOR]['permissions'].append({'action':'shell','resource':'*','effect':'allow'})
    assert n.check_native(got, wanted)


def test_missing_diff_and_bad_env():
    with pytest.raises(ValueError):
        n.prepare_native('security','foo',ENV)
    with pytest.raises(ValueError):
        n.native_config('tdd',{})


@pytest.mark.parametrize('case', ['good','running','wrong_role','missing','extra','exit','partial','same_id','failed','empty'])
def test_child_evidence(case):
    req = n.prepare_native('security','task',ENV,staged_diff='diff')
    root = n.SessionEvidence('r',None,n.PARENT,'succeeded','parent PASS')
    child = n.SessionEvidence('c','r',n.AUDITOR,'succeeded','VERDICT: FAIL')
    sessions = (root, child)
    if case == 'running':
        sessions = (root,n.SessionEvidence('c','r',n.AUDITOR,'running','PASS'))
    if case == 'wrong_role':
        sessions = (root,n.SessionEvidence('c','r',n.DEVELOPER,'succeeded','PASS'))
    if case == 'missing':
        sessions = (root,)
    if case == 'extra':
        sessions += (child,)
    if case == 'same_id':
        sessions = (root,n.SessionEvidence('r','r',n.AUDITOR,'succeeded','PASS'))
    if case == 'failed':
        sessions = (root,n.SessionEvidence('c','r',n.AUDITOR,'failed','PASS'))
    if case == 'empty':
        sessions = (root,n.SessionEvidence('c','r',n.AUDITOR,'succeeded',''))
    result = n.verified_child(req,'r',sessions,exit_code=1 if case=='exit' else 0,stream_complete=case!='partial')
    assert result == ('VERDICT: FAIL' if case=='good' else None)


def test_native_probe_fake(monkeypatch,tmp_path):
    fake = tmp_path / 'opencode'
    fake.write_text('#!/usr/bin/env python3\nimport os\nprint(os.environ["OPENCODE_CONFIG_CONTENT"])\n')
    fake.chmod(0o755)
    monkeypatch.setenv('OPENCODE_RUNTIME','v2')
    monkeypatch.setenv('AGENT_PERMISSIONS_ENABLED','true')
    monkeypatch.setenv('AGENT_ALLOW_GIT_WRITE','false')
    assert ap._probe(str(fake),None,5,native_phase='tdd')[0] is True
