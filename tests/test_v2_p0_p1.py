"""Offline contract tests of the P0/P1 integration. No claim of live Docker/AI."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_real_publish as pub
from opencode_pipeline.v2_worktree_guard import pack_tree
from scripts import v2_actions as actions
from scripts import v2_issue_lifecycle as life
from tests.test_v2_actions import BASE, ROW, FeedbackAPI
from tests.test_v2_real_git import candidate, setup
from tests.test_v2_real_publish import qualified as qualified


class Remote:
    branch='opencode-v2/issue-10-aabbcc'
    def __init__(self,state='closed',branch=False):
        self.state=state
        self.has_branch=branch
    def request(self,path,**kw):
        if '/merge_requests?' in path:
            return [{'source_branch':self.branch,'target_branch':'main','state':self.state,'sha':'b'*40,'iid':32}]
        if '/repository/branches?' in path:
            return [{'name':self.branch}] if self.has_branch else []
        if '/repository/branches/' in path:
            return {'name':self.branch,'commit':{'id':'b'*40}}
        raise AssertionError(path)


@pytest.mark.parametrize('exists',[False,True])
def test_closed_mr_never_prevents_reprocessing(exists):
    assert actions.previous_work(Remote(branch=exists),'example/app',10,'main') is None


def test_resume_open_mr_uses_exact_head():
    assert actions.previous_work(Remote('opened',True),'example/app',10,'main')=={'branch':Remote.branch,'head':'b'*40,'mr_iid':32}
    assert actions.previous_work(Remote('merged'),'example/app',10,'main')=={'merged':True}


def test_explicit_resume_and_custom_status_names():
    cfg=actions.settings(BASE | {'STATUS_LABEL_TODO':'workflow::todo','STATUS_LABEL_ERROR':'workflow::error','STATUS_LABEL_IN_PROGRESS':'workflow::doing','STATUS_LABEL_TO_TEST':'workflow::review'})
    row=ROW | {'labels':['workflow::error','repo::app']}
    assert actions.select_issue(row,cfg,10,resume=True)==('app','example/app','main')
    with pytest.raises(ValueError):
        actions.select_issue(row,cfg,10)
    api=FeedbackAPI()
    api.row=row
    before=pub.issue_snapshot(api,cfg['tasks'],10,cfg['authors'])
    life.transition(api,cfg,10,before,'workflow::error','workflow::doing')
    assert api.row['labels']==['workflow::doing','repo::app']


def test_rate_cooldown_only_authenticated_notes():
    cfg=actions.settings(BASE)
    cfg['_token_user']='operator'
    now=datetime.now(UTC)
    def note(who,delta):
        return {'author':{'username':who},'created_at':(now-timedelta(seconds=delta)).isoformat(),'body':life.RATE_MARKER+'\nHTTP 429'}
    notes=[note('other',1),note('operator',1),note('operator',7*3600)]
    assert len(life.recent_rate_limits(None,cfg,notes,now=now))==1
    assert life.cooldown(None,cfg,notes)


def test_provenance_reuses_v1_checks():
    cfg=actions.settings(BASE)
    cfg['_token_user']='operator'
    with pytest.raises(ValueError,match='provenance-rejected'):
        life.provenance(None,cfg,10,lambda *a:[{'action':'add','label':{'name':'status::todo'},'user':{'username':'other'}}],[])
    with pytest.raises(ValueError,match='provenance-rejected'):
        life.provenance(None,cfg,10,lambda *a:[],[{'system':True,'body':'changed the description','author':{'username':'other'}}])


def test_resumed_push_uses_nonempty_expected_ref(monkeypatch,tmp_path):
    def run(args,**kwargs):
        assert '--force-with-lease=refs/heads/'+Remote.branch+':'+('a'*40) in args
        assert 'fake-secret' not in str(args)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(pub.subprocess,'run',run)
    pub.push_new(tmp_path,'https://gitlab.com','example/app',Remote.branch,'b'*40,'fake-secret',expected='a'*40)


def test_retest_after_review_correction_and_commit_message(tmp_path,monkeypatch):
    _,oid,out=setup(tmp_path,monkeypatch)
    first=candidate(tmp_path,out)
    root=tmp_path/'export'
    (root/'app.py').write_text('value = 3\n')
    fixed=tmp_path/'fixed.tar'
    fixed.write_bytes(pack_tree(root,exclude_generated=True)[0])
    monkeypatch.setattr(real,'load_lock',lambda *a:{'images':{}})
    monkeypatch.setattr(real,'Docker',lambda:SimpleNamespace())
    tests=[]
    calls=[]
    def test(repo,*a,**kw):
        tests.append((repo/'app.py').read_text())
        return SimpleNamespace(exit_code=0,stdout='PASS',stderr='')
    def review(repo,raw,report):
        calls.append((repo/'app.py').read_text())
        if len(calls)==1:
            return {'candidate':fixed,'reports':[{'kind':'review','status':'COMPLETED','text':'VERDICT: FAIL'}]}
        return {'commit_message':'fix(app): verify corrected value','reports':[{'kind':'review','status':'COMPLETED','text':'VERDICT: PASS'}]}
    monkeypatch.setattr(real,'run_tests_v2',test)
    row=real.qualify(out,first,('app.py',),out/'lock',out/'seccomp',out/'scanner','a'*64,after_tests=review,review_corrections=1)
    assert row['status']=='PASS' and row['review_corrections']==1 and tests==calls==['value = 2\n','value = 3\n']
    assert real.git(out/'candidate','log','-1','--format=%s').decode().strip()=='fix(app): verify corrected value'


def test_phase_model_options_respect_v1_precedence():
    options=actions.review_options({'MODEL_FIX':'opencode/fix','ECC_MODEL':'opencode/shared','ECC_MODEL_BUILD_FIX':'opencode/build','ECC_COMMIT_MESSAGE_ENABLED':'true','ECC_BUILD_FIX_ENABLED':'true'},'opencode/dev')
    assert options['fix_model']=='opencode/fix' and options['build_model']=='opencode/build' and options['commit_model']=='opencode/shared'
    assert options['build_fix'] and options['commit_message']


def test_secondary_services_no_fabricated_review_when_unavailable(tmp_path,monkeypatch):
    service=svc.Services(tmp_path,{},tmp_path/'seccomp',tmp_path/'scanner','a'*64,{},'net','secret',tmp_path/'ecc.zip',
         {'calls':4,'seconds':10,'review':True,'security':False,'shield':False,'commit_message':False,'review_fixes':1},None,
         {'iid':10,'project':'example/app'},'opencode/big-pickle')
    monkeypatch.setattr(svc,'git',lambda *a,**kw:b'diff')
    def unavailable(*a,**kw):
        raise RuntimeError('offline')
    monkeypatch.setattr('scripts.ecc_v2_port.real_guidance.guidance',unavailable)
    row=service.after_tests(tmp_path,b'raw',{'changed':['app.py']},lambda *a:pytest.fail('no correction from unavailable review'))
    assert row['reports'][0]['status']=='UNAVAILABLE' and not row.get('candidate')




def test_resume_publication_reuses_open_mr(qualified,monkeypatch):
    _,out,result,forge=qualified
    before=result['commit_before']
    after=result['commit_after']
    branch='opencode-v2/issue-7-existing'
    forge.refs[branch]=before
    forge.mr={'iid':5,'source_branch':branch,'target_branch':'main','sha':before,'state':'opened','draft':True,'web_url':forge.base+'/team/code/-/merge_requests/5'}
    def push(repo,base,project,ref,oid,token,*,expected):
        assert ref==branch and expected==before and oid==after
        forge.refs[ref]=oid
        forge.mr['sha']=oid
    monkeypatch.setattr(pub,'push_new',push)
    issue=pub.issue_snapshot(forge,'team/tasks',7,('trusted',))
    row=pub.publish_draft(forge,'dummy',out,result,'team/code','main',issue,('trusted',),resume_work={'branch':branch,'head':before,'mr_iid':5,'target_commit':before})
    assert row['published'] and row['publication']['mr_iid']==5 and not forge.posts


def test_orphan_age_requires_real_timestamp():
    now=datetime.now(UTC)
    assert life.old_enough({'updated_at':(now-timedelta(hours=3)).isoformat()},now-timedelta(hours=2))
    assert not life.old_enough({'updated_at':'invalid'},now)
