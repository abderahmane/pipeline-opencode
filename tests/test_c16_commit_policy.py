"""Actual local Git gates; provider, scanner and Docker are explicit fixtures."""
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_real_git as real
from opencode_pipeline.operational_limits import ABSOLUTE_CEILINGS, parse
from opencode_pipeline.v2_commit_policy import (
    disabled_subject,
    identity,
    strict_subject,
)
from scripts import v2_actions
from tests.test_v2_real_git import candidate, setup


@pytest.mark.parametrize('text', [
    '', 'OpenCode V2: verified pilot candidate', 'VERDICT: PASS',
    'Review:\nfix(app): update', 'fix: update\nAPPROVE',
    '`fix: change`', 'fix: a\x00b', 'fix: a\u202eb', 'fix: ' + 'a'*72,
])
def test_reject_invalid_subject(text):
    assert strict_subject(text) is None


def test_identity_and_disabled_title():
    assert identity(None, None) is None
    assert identity('Bot', 'bot@example.org') == ('Bot', 'bot@example.org')
    assert disabled_subject('  Add API  ') == 'chore: Add API'
    assert disabled_subject('bad\nname') == 'chore: apply verified changes'
    for name, email in [('Bot', ''), ('', 'a@example.org'), ('A\nB', 'a@example.org'), ('A', 'bad')]:
        with pytest.raises(ValueError, match='invalid-v2-git-identity'):
            identity(name, email)
    assert v2_actions.review_options({'GIT_AUTHOR_NAME':'Bot','GIT_AUTHOR_EMAIL':'bot@example.org'},'opencode/dev')['git_author_name']=='Bot'


@pytest.mark.parametrize('name,value', list(ABSOLUTE_CEILINGS.items()))
def test_absolute_security_ceiling(name, value):
    import json

    assert parse(json.dumps({name:value}))[name]==value
    with pytest.raises(ValueError, match='absolute-operational-limit'):
        parse(json.dumps({name:value+1}))


@pytest.mark.parametrize('enabled,reply,scan_ok,expected', [
    (True, 'feat(api): add stats', True, 'PASS'),
    (True, 'VERDICT: PASS\nfix: example', True, 'FAIL'),
    (True, '', True, 'FAIL'),
    (True, 'feat(api): add stats', False, 'FAIL'),
    (False, 'not called', True, 'DISABLED'),
])
def test_service_selects_dedicated_command(tmp_path, monkeypatch, enabled, reply, scan_ok, expected):
    service=svc.Services(tmp_path,{},tmp_path/'seccomp',tmp_path/'scanner','a'*64,{},'net','fixture-key',
                         tmp_path/'ecc.zip', {'commit_message':enabled,'commit_model':'opencode/test'},None,
                         {'iid':3,'title':'Add api'},'opencode/big-pickle')
    monkeypatch.setattr(svc,'git',lambda *a,**kw:b'diff')
    commands=[]
    def call(raw,kind,prompt,**kwargs):
        commands.append((kind,kwargs['command'],kwargs['model']))
        return reply
    def scan(*a,**kw):
        if not scan_ok:
            raise ValueError('scanner rejected')
    monkeypatch.setattr(service,'call',call)
    monkeypatch.setattr(svc,'scan_output',scan)
    result=service.after_tests(tmp_path,b'raw',{'changed':['app.py']},lambda *a:pytest.fail('unexpected generation'))
    assert commands==([('commit_message','commit-message','opencode/test')] if enabled else [])
    if expected=='PASS':
        assert result['commit_message']==reply and not result.get('blocked')
    elif expected=='FAIL':
        assert result['blocked']=='ecc-commit-message-invalid-or-unavailable'
    else:
        assert result['commit_message'] is None and not result.get('blocked')


@pytest.mark.parametrize('message,blocked,scan_ok,expected', [
    ('fix: correct result',None,True,'PASS'),
    (None,None,True,'BLOCKED'),
    ('review: looks good',None,True,'BLOCKED'),
    ('fix: correct result',None,False,'BLOCKED'),
    ('fix: correct result','review-failed',True,'BLOCKED'),
    ('fix: correct result','scope-failed',True,'BLOCKED'),
    ('fix: correct result','security-unavailable',True,'BLOCKED'),
])
def test_local_commit_guard(tmp_path, monkeypatch, message, blocked, scan_ok, expected):
    source, oid, out=setup(tmp_path,monkeypatch)
    archive=candidate(tmp_path,out)
    monkeypatch.setattr(real,'load_lock',lambda *a:{'images':{}})
    monkeypatch.setattr(real,'Docker',lambda:SimpleNamespace())
    monkeypatch.setattr(real,'run_tests_v2',lambda *a,**kw:SimpleNamespace(exit_code=0))
    def scan(*a,**kw):
        if not scan_ok:
            raise ValueError('secret')
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output',scan)
    row=real.qualify(out,archive,('app.py',),out/'lock',out/'seccomp',out/'scanner','a'*64,
                     after_tests=lambda *a:{'commit_message':message,'blocked':blocked,'reports':[]},
                     commit_message_required=True,git_identity=('Test bot','bot@example.org'))
    assert row['status']==expected
    assert real.git(source,'rev-parse','HEAD').decode().strip()==oid
    if expected=='BLOCKED':
        assert row['commit_after'] is None
        assert real.git(out/'candidate','rev-parse','HEAD').decode().strip()==oid
    else:
        assert row['commit_metadata']['source']=='ecc'
        assert real.git(out/'candidate','log','-1','--format=%an <%ae>').decode().strip()=='Test bot <bot@example.org>'
        assert real.git(out/'candidate','log','-1','--format=%s').decode().strip()==message



def test_v2_ext_optional_central_model_policy():
    import json

    from scripts.v2_ext_central_model_policy import preflight

    model='opencode/big-pickle'
    raw=json.dumps({'enabled': True, 'models':[model], 'active_model':model})
    assert preflight('',model,{'review_model':'other'}) is None
    assert preflight(raw,model,{'review_model':model})['active_model']==model
    with pytest.raises(ValueError,match='v2-model-policy-mismatch'):
        preflight(raw,model,{'agent_models':{'code-reviewer':'other'}})
    with pytest.raises(ValueError,match='v2-central-config-disabled'):
        preflight('{}',model,{})
    with pytest.raises(ValueError,match='v2-central-modules-not-integrated'):
        preflight(json.dumps({'enabled':True,'models':[model],'active_model':model,
                              'modules':{'architecture':{'enabled':True}}}),model,{})


def test_pinned_catalogue_uses_local_commit_prompt(tmp_path, monkeypatch):
    import json

    from opencode_pipeline.v2_ecc_commands import names
    from opencode_pipeline.v2_review_reports import review_config

    assert 'commit-message' not in names()
    service=svc.Services(tmp_path,{},tmp_path/'seccomp',tmp_path/'scanner','a'*64,{},'net','fixture-key',
                         tmp_path/'ecc.zip', {'calls':4,'seconds':10},None,
                         {'iid':3,'title':'Add api'},'opencode/big-pickle')
    monkeypatch.setattr('scripts.ecc_v2_port.real_guidance.guidance',lambda *a:pytest.fail('nonexistent native command'))
    monkeypatch.setattr('opencode_pipeline.v2_native_provider.route',lambda *a:({},'fixture-key','model'))
    def review(*a,**kw):
        recipe=kw['recipe']
        assert recipe['command']=='' and recipe['agent']=='planner'
        assert kw['role_override']=='planner'
        cfg=json.loads(review_config(kw['model'],'planner',recipe['agent_guidance'],4,10,subject_only=True))
        assert 'Return only the requested commit subject' in cfg['agents']['planner']['system']
        assert not cfg.get('commands')
        assert any(r.get('action')=='shell' and r.get('effect')=='deny' for r in cfg['permissions'])
        return {'kind':'commit_message','status':'COMPLETED','text':'feat(api): add stats'}
    monkeypatch.setattr(svc,'review_one',review)
    row=service.call_row(b'raw','commit_message','subject only',command='commit-message')
    assert row['status']=='COMPLETED' and row['command']=='commit-message' and row['command_origin']=='controller-local'


def test_disabled_central_policy_does_not_import_v2_graph():
    import subprocess
    import sys

    code = """
import importlib.abc
import sys
class MissingCentral(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'scripts.v2_ext_central_config':
            raise ModuleNotFoundError('fixture central missing', name=fullname)
sys.meta_path.insert(0, MissingCentral())
from scripts.v2_ext_central_model_policy import preflight
assert preflight('', 'fixture/model', {}) is None
try:
    preflight('{}', 'fixture/model', {})
except ValueError as exc:
    assert str(exc) == 'v2-central-runtime-dependency-unavailable'
else:
    raise AssertionError('enabled policy silently skipped')
"""
    result = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_runtime_smoke_offline(capsys):
    from scripts import v2_runtime_smoke

    assert v2_runtime_smoke.main() == 0
    assert 'V2 RUNTIME SMOKE: PASS' in capsys.readouterr().out
