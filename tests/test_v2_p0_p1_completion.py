"""Local Git integration and controller contracts. No real Docker or AI."""
import json
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_ecc_commands as commands
from opencode_pipeline import v2_native_provider as native
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_resume as resume
from opencode_pipeline import v2_tdd as tdd
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_actions as actions


def commit(repo, name, content):
    (repo/name).write_text(content)
    real.git(repo,'add','--',name)
    real.git(repo,'commit','-m',name)
    return real.git(repo,'rev-parse','HEAD').decode().strip()


def diverged(tmp_path, conflict=False):
    repo=tmp_path/'git'
    repo.mkdir()
    real.git(repo,'init')
    real.git(repo,'symbolic-ref','HEAD','refs/heads/main')
    base=commit(repo,'app.py','value = 1\n')
    real.git(repo,'checkout','-b','feature')
    head=commit(repo,'app.py','value = 2\n')
    real.git(repo,'checkout','main')
    target=commit(repo,'app.py' if conflict else 'new.py','value = 3\n')
    return repo,base,head,target


def test_real_git_divergence_merge_preserves_both_parents(tmp_path):
    repo,base,head,target=diverged(tmp_path)
    integrated=resume.integrate(repo,head,target)
    assert real.git(repo,'rev-list','--parents','-n','1',integrated).decode().split()==[integrated,head,target]
    assert real.git(repo,'show',integrated+':app.py')==b'value = 2\n'
    assert real.git(repo,'show',integrated+':new.py')==b'value = 3\n'
    assert real.git(repo,'rev-parse','HEAD').decode().strip()==target
    assert resume.integrate(repo,integrated,target)==integrated


def test_conflict_does_not_publish_or_modify_existing_branch(tmp_path):
    repo,base,head,target=diverged(tmp_path,True)
    with pytest.raises(ValueError,match='resume-merge-conflict'):
        resume.integrate(repo,head,target)
    assert real.git(repo,'rev-parse','feature').decode().strip()==head
    assert real.git(repo,'rev-parse','main').decode().strip()==target


def test_retest_recovery_uses_existing_commit_without_inference(tmp_path,monkeypatch):
    repo,base,head,target=diverged(tmp_path)
    merged=resume.integrate(repo,head,target)
    monkeypatch.setattr(real,'scan_archive',lambda *a:{'status':'PASS'})
    monkeypatch.setattr(resume,'load_runtime_manifest',lambda *a:{'images':{}})
    monkeypatch.setattr(resume,'Docker',lambda:SimpleNamespace())
    monkeypatch.setattr(resume,'run_tests_v2',lambda candidate,*a,**kw:SimpleNamespace(exit_code=0,stdout='actual fixture',stderr=''))
    out=tmp_path/'resume'
    row=resume.retest(repo,merged,out,tmp_path/'lock',tmp_path/'seccomp',tmp_path/'scanner','a'*64,target_commit=target,test_profile='python-unittest',timeout=10,runtime_unqualified=True,progress=None)
    assert row['status']=='PASS' and row['resumed_publication'] and row['provider_called'] is False
    assert row['commit_after']==merged and json.loads((out/'resume-tests.json').read_text())==row


def test_all_sealed_command_names_and_roles_registered_read_only():
    from opencode_pipeline.v2_review_reports import review_config
    assert len(commands.names())==26 and len(commands.roles())==25
    for name in commands.names():
        recipe={'command':name,'agent':'planner','template':'Original $ARGUMENTS'}
        cfg=json.loads(commands.register(review_config('opencode/big-pickle','planner','test',6,180),recipe,'planner'))
        assert cfg['commands'][name]['agent']=='planner'
        assert cfg['commands'][name]['template'].startswith('Original $ARGUMENTS')
        assert {'action':'write','resource':'*','effect':'deny'} in cfg['agents']['planner']['permissions']
    with pytest.raises(ValueError):
        commands.register(native.config('opencode/big-pickle',(),6,180),{'command':'evil','template':'$ARGUMENTS'},'pipeline-edit')


def test_distinct_provider_keys_and_native_model_selection(tmp_path):
    key=tmp_path/'router.key'
    key.write_text('router-secret')
    key.chmod(0o600)
    cfg={'provider':'opencode','base_url':native.ROUTES['opencode'][0],'proxy_image':'sha256:'+'a'*64}
    routed,secret,model=native.route('openrouter/example/free:free',cfg,'zen-secret',{'openrouter':str(key)})
    assert secret=='router-secret' and model=='example/free:free' and routed['provider']=='openrouter'
    assert native.route('opencode/big-pickle',cfg,'zen-secret',{})[1]=='zen-secret'
    with pytest.raises(ValueError,match='credential-missing'):
        native.route('openrouter/example/free:free',cfg,'zen-secret',{})
    assert 'OPENROUTER_API_KEY' in native.stage('openrouter/example/free:free',3,60)
    assert actions.provider_api_key({'OPENROUTER_API_KEY':'router-secret'},'','openrouter/example/free:free')=='router-secret'
    opt=actions.review_options({'ECC_MODEL_REVIEW':'openrouter/example/free:free','ECC_HOOK_PROFILE':'minimal','ECC_DISABLED_HOOKS':'post:edit:console-warn','ECC_NATIVE_COMMANDS':'plan,security,plan,unknown','ECC_PARALLEL_AUDITS':'true'},'opencode/big-pickle')
    assert opt['review_model'].startswith('openrouter/') and opt['parallel_audits']
    assert opt['extra_commands']==['plan','security'] and opt['hook_profile']=='minimal'


def test_tdd_tests_only_and_assertion_evidence(tmp_path):
    root=tmp_path/'work'
    root.mkdir()
    (root/'app.py').write_text('value=1\n')
    _,baseline=pack_tree(root,exclude_generated=True)
    (root/'tests').mkdir()
    (root/'tests/test_new.py').write_text('assert False\n')
    raw,_=pack_tree(root,exclude_generated=True)
    assert set(tdd.test_only(raw,baseline,'python-unittest'))=={'tests/test_new.py'}
    assert tdd.observed_failure('FAIL: test_value (test_new.Test)\nAssertionError: 1 != 2',('tests/test_new.py',))
    assert not tdd.observed_failure('ModuleNotFoundError: test_new',('tests/test_new.py',))
    assert not tdd.observed_failure('FAIL: unrelated test',('tests/test_new.py',))
    (root/'app.py').write_text('value=2\n')
    with pytest.raises(ValueError):
        tdd.test_only(pack_tree(root,exclude_generated=True)[0],baseline,'python-unittest')


def test_command_api_native_sequence_and_final_identity():
    import subprocess

    from opencode_pipeline.v2_command_api import launcher, text_events
    script=launcher('quoted " data; $(not executed)', 'planner','opencode/big-pickle','plan')
    subprocess.run(['sh','-n'],input=script,text=True,check=True)
    assert '--command' not in script
    assert script.index('session.create') < script.index('session.switchModel') < script.index('session.command') < script.index('/wait') < script.index('/message?')
    message={'type':'assistant','agent':'planner','model':{'providerID':'opencode','id':'big-pickle'},'finish':'stop','content':[{'type':'text','text':'actual report'}]}
    raw=json.dumps({'data':[{'type':'idle','outcome':'succeeded'},message]}).encode()
    assert json.loads(text_events(raw,'planner','opencode/big-pickle'))['part']['text']=='actual report'
    with pytest.raises(ValueError):
        text_events(raw,'planner','openrouter/free')
    with pytest.raises(ValueError):
        text_events(json.dumps({'data':[{'type':'idle','outcome':'failed'},message]}).encode(),'planner','opencode/big-pickle')


def test_audits_concurrent_independent_slots(tmp_path,monkeypatch):
    from threading import Barrier

    from opencode_pipeline import v2_phase_services as svc
    barrier=Barrier(2,timeout=3)
    service=svc.Services(tmp_path,{},tmp_path/'seccomp',tmp_path/'scanner','a'*64,{'proxy_image':'proxy'},'net','secret',tmp_path/'ecc.zip',
        {'review':True,'security':True,'parallel_audits':True,'shield':False},None,{'iid':10,'project':'example/app'},'opencode/big-pickle')
    monkeypatch.setattr(svc,'git',lambda *a,**kw:b'diff')
    monkeypatch.setattr('opencode_pipeline.v2_docker.Docker',lambda:object())
    monkeypatch.setattr('opencode_pipeline.v2_real_runtime.direct_proxy',lambda *a:None)
    def call(raw,kind,prompt,**kw):
        assert kw['parallel_slot']=={'review':61,'security':62}[kind]
        barrier.wait()
        return {'kind':kind,'status':'COMPLETED','text':'VERDICT: PASS'}
    monkeypatch.setattr(service,'call_row',call)
    row=service.after_tests(tmp_path,b'raw',{},None)
    assert [r['kind'] for r in row['reports']]==['review','security','shield']
