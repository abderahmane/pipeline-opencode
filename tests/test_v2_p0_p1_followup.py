"""Offline regression tests; real Git and local test execution, mocked model/Docker."""
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_real_flow as flow
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_tdd as tdd
from opencode_pipeline.v2_command_api import text_events
from opencode_pipeline.v2_ecc_commands import names
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_actions as actions
from tests.test_v2_real_git import setup
from tests.test_v2_real_publish import qualified as qualified


def test_publication_recovery_requires_independent_opt_in_for_rework():
    orphan={'mr_iid':None}
    opened={'mr_iid':32}
    for requested in ('','10'):
        assert actions.publication_recovery(orphan,requested=requested)
        assert actions.publication_recovery(opened,requested=requested)
        assert not actions.publication_recovery(None,requested=requested)
    assert actions.publication_recovery(orphan,requested='10',rework=True)
    assert not actions.publication_recovery(opened,requested='10',rework=True)
    with pytest.raises(ValueError,match='v2-rework-requires-explicit-issue'):
        actions.publication_recovery(opened,requested='',rework=True)


def test_all_ecc_commands_explicit_and_profiles_are_preserved():
    options=actions.review_options({'ECC_NATIVE_COMMANDS':'all,plan','ECC_HOOK_PROFILE':'standard','ECC_DISABLED_HOOKS':'post:edit:format','ECC_TDD_REQUIRED':'true'},'opencode/big-pickle')
    assert options['extra_commands']==sorted(names())
    assert options['hook_profile']=='standard' and options['disabled_hooks']=='post:edit:format'
    assert options['tdd_required']
    assert not actions.review_options({'ECC_NATIVE_COMMANDS':'all','ECC_ENABLED':'false'},'opencode/big-pickle')['extra_commands']


@pytest.mark.parametrize('bad',[[None], [{'type':'idle','outcome':'succeeded'}, {'type':'assistant','agent':'planner','model':{'providerID':'opencode','id':'big-pickle'},'finish':'stop','content':[None]}]])
def test_native_command_rejects_malformed_messages(bad):
    with pytest.raises(ValueError):
        text_events(json.dumps({'data':bad}).encode(),'planner','opencode/big-pickle')


@pytest.mark.parametrize('variant,expected,status,calls',[
    ('refactor','RED_GREEN_REFACTOR_OBSERVED','PASS',3),
    ('no_refactor_needed','RED_GREEN_REFACTOR_OBSERVED','PASS',3),
    ('red_not_observed','RED_NOT_OBSERVED','BLOCKED',1),
    ('refactor_unavailable','RED_GREEN_OBSERVED','BLOCKED',3),
    ('characterization','CHARACTERIZATION_GREEN','PASS',1),
    ('characterization_fails','CHARACTERIZATION_FAILED','BLOCKED',1),
    ('red_not_observed_optional','RED_NOT_OBSERVED','BLOCKED',1),
    ('changed_red','RED_OBSERVED','FAIL',2),
])
def test_native_tdd_real_git_and_local_unittest(tmp_path,monkeypatch,variant,expected,status,calls):
    source,oid,_=setup(tmp_path,monkeypatch)
    out=tmp_path/'native-tdd'
    key=tmp_path/'key'
    key.write_text('local-test-credential')
    key.chmod(0o600)
    cfg={'provider':'opencode','base_url':'https://opencode.ai/inference/openai/v1','proxy_image':'dummy'}
    monkeypatch.setattr(flow,'load_config',lambda *a:cfg)
    for module in (flow,real):
        monkeypatch.setattr(module,'load_runtime_manifest',lambda *a:{'images':{}})
        monkeypatch.setattr(module,'Docker',lambda:SimpleNamespace())
    monkeypatch.setattr('scripts.ecc_v2_port.real_guidance.guidance',lambda _,command:{'command':command,'agent':'tdd-guide' if command=='tdd' else 'refactor-cleaner','template':'$ARGUMENTS'})
    records=[]
    def local_tests(repo,*args,**kwargs):
        # Real local Python test runs over synthetic test fixtures only. Docker,
        # image verification and provider transport are deliberately not exercised.
        if kwargs.get('omit_new_tests'):
            command=[sys.executable,'-B','-m','unittest','discover','-s','tests','-p','test_app.py']
        else:
            command=[sys.executable,'-B','-m','unittest','discover','-s','tests']
        result=subprocess.run(command,cwd=repo,capture_output=True,text=True,timeout=10)
        records.append((repo.name,kwargs.get('required_new_tests'),result.returncode))
        return SimpleNamespace(exit_code=result.returncode,stdout=result.stdout,stderr=result.stderr)
    monkeypatch.setattr(real,'run_tests_v2',local_tests)
    monkeypatch.setattr(tdd,'run_tests_v2',local_tests)
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_output',lambda *a,**k:None)
    produced=[]
    def producer(raw,prompt,dest,allowed,*args,**kwargs):
        n=len(produced)
        produced.append(kwargs.get('command_recipe',{}).get('command'))
        folder=tmp_path/f'fixture-{n}'
        folder.mkdir()
        shutil.copytree(source,folder,dirs_exist_ok=True,ignore=shutil.ignore_patterns('.git'))
        test='import unittest\nfrom app import value\nclass TestRed(unittest.TestCase):\n def test_value(self): self.assertEqual(value, 2)\n'
        if variant in ('red_not_observed','red_not_observed_optional','characterization'):
            test=test.replace('value, 2','value, 1')
        if variant=='changed_red' and n>0:
            test=test.replace('value, 2','value, 2+0')
        (folder/'tests/test_red.py').write_text(test)
        if n>0:
            (folder/'app.py').write_text('value = 2\n')
        if n==2:
            if variant=='refactor_unavailable':
                raise RuntimeError('fixture failure')
            if variant=='refactor':
                (folder/'app.py').write_text('value = 1 + 1\n')
        path=dest/f'candidate-{n}.tar'
        path.write_bytes(pack_tree(folder,exclude_generated=True)[0])
        return path
    monkeypatch.setattr(flow,'produce',producer)
    phases=[]
    result=flow.run(source,oid,out,'change value',('app.py',),tmp_path/'lock',tmp_path/'seccomp',tmp_path/'scanner','a'*64,key_file=key,model='opencode/big-pickle',egress='net',authorized=True,max_corrections=0,provider_config=tmp_path/'provider.json',runtime_unqualified=True,progress=phases.append,ecc_source=tmp_path/'ecc.zip',issue={'iid':10,'project':'example/app'},phase_options={'tdd':True,'tdd_required':variant!='red_not_observed_optional','tdd_mode':'characterization' if variant.startswith('characterization') else 'red-green','tdd_refactor':True,'calls':2,'seconds':30})
    assert result['status']==status, result
    assert result['tdd_status']==expected
    assert len(produced)==calls
    assert records[0][2]==0
    if variant in ('red_not_observed','red_not_observed_optional','characterization'):
        assert records[1][2]==0 and 'DEVELOPMENT' not in phases
        if variant=='characterization':
            assert 'TDD_RED' not in phases and 'TDD_GREEN' not in phases and 'TDD_REFACTOR' not in phases
            assert 'CHARACTERIZATION_TESTS' in phases
            assert (out/'candidate/app.py').read_text()==(source/'app.py').read_text()
            assert result['changed']==['tests/test_red.py']
    elif variant=='characterization_fails':
        assert records[1][2]==1 and 'DEVELOPMENT' not in phases
    elif variant=='changed_red':
        assert records[1][2]==1 and 'TDD_GREEN' not in phases and 'COMMIT' not in phases
    else:
        assert records[1][2]==1 and 'TDD_GREEN' in phases
        assert produced==['tdd',None,'refactor-clean']
    assert not result['published'] and not result['production_ready']
    assert (out/'review.bundle').exists()==(status=='PASS')
    if variant=='refactor':
        assert len(records)==6 and (out/'candidate/app.py').read_text()=='value = 1 + 1\n'
        assert records[-1][2]==0




@pytest.mark.parametrize('existing_mr',[False,True])
def test_resume_publication_no_model_no_duplicate_push(qualified,tmp_path,monkeypatch,existing_mr):
    from opencode_pipeline import v2_real_publish as pub
    from opencode_pipeline import v2_resume as resume
    _,old,result,forge=qualified
    after=result['commit_after']
    before=result['commit_before']
    forge.refs[forge.branch]=after
    if existing_mr:
        forge.mr=dict(iid=5,source_branch=forge.branch,target_branch='main',sha=after,state='opened',draft=True,web_url=forge.base+'/team/code/-/merge_requests/5')
    monkeypatch.setattr(pub,'GitLab',lambda *a:forge)
    monkeypatch.setattr(pub,'run',lambda *a,**k:pytest.fail('must not launch development'))
    monkeypatch.setattr(pub,'push_new',lambda *a,**k:pytest.fail('must not push identical commit'))
    monkeypatch.setattr(resume,'load_runtime_manifest',lambda *a:{'images':{}})
    monkeypatch.setattr(resume,'Docker',lambda:SimpleNamespace())
    def local_test(repo,*a,**k):
        assert (repo/'app.py').read_text()=='value = 2\n'
        r=subprocess.run([sys.executable,'-B','-m','unittest','discover','-s','tests'],cwd=repo,capture_output=True,text=True,timeout=10)
        return SimpleNamespace(exit_code=r.returncode,stdout=r.stdout,stderr=r.stderr)
    monkeypatch.setattr(resume,'run_tests_v2',local_test)
    gitkey=tmp_path/'git-key'
    gitkey.write_text('local-test-credential')
    gitkey.chmod(0o600)
    out=tmp_path/'resumed'
    row=pub.issue_run(old/'candidate',after,out,('app.py',),tmp_path/'lock',tmp_path/'seccomp',tmp_path/'scanner','a'*64,base=forge.base,project='team/code',target='main',issue_project='team/tasks',iid=7,authors=('trusted',),gitlab_key=gitkey,publish=True,authorized=True,key_file=tmp_path/'no-provider-key',model='opencode/big-pickle',egress='net',runtime_unqualified=True,resume_work={'branch':forge.branch,'head':after,'mr_iid':5 if existing_mr else None,'target_commit':before,'local_commit':after,'recover_publication':True})
    assert row['status']=='PASS' and row['published'] and row['provider_called'] is False
    assert row['resumed_publication'] and not row['production_ready']
    assert len(forge.posts)==(0 if existing_mr else 1)
