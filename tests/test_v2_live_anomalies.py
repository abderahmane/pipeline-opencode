import hashlib
import json
import pytest
from opencode_pipeline import v2_tdd as tdd, v2_phase_services as svc
from opencode_pipeline.v2_live_evidence import generation_evidence
from scripts import v2_actions as actions


def test_native_workflow_strict_defaults_and_characterization():
    opt=actions.review_options({'V2_AUTO_PREPARE':'true'},'opencode/big-pickle')
    assert opt['tdd_required'] and opt['tdd_mode']=='red-green' and opt['parallel_audits']
    assert actions.review_options({'ECC_TDD_MODE':'characterization'},'opencode/big-pickle')['tdd_mode']=='characterization'
    with pytest.raises(ValueError,match='tdd-mode-invalid'):
        actions.review_options({'ECC_TDD_MODE':'guess'},'opencode/big-pickle')


def test_red_observation_is_tied_to_new_test_failure():
    path=('test/issue_10.test.js',)
    assert not tdd.observed_failure('PASS test/issue_10.test.js\nFAIL test/todos.test.js\nAssertionError',path)
    assert tdd.observed_failure('FAIL test/issue_10.test.js\nExpected: true\nReceived: false',path)
    assert not tdd.observed_failure('FAIL test/issue_10.test.js\nCannot find module',path)


def service(tmp_path, **kw):
    return svc.Services(tmp_path,{},tmp_path/'seccomp',tmp_path/'scanner','a'*64,{},'net','secret',tmp_path/'ecc.zip',{'plan_skill':True,'review':True,'security':False,'shield':False,'review_fixes':1,**kw},None,{'iid':10,'project':'example/app'},'opencode/big-pickle')


@pytest.mark.parametrize('answer,blocked',[('PLAN_READY\nImplement X',False),('**DECISION_REQUIRED**: impossible',True),('WAITING FOR CONFIRMATION',True),('',True)])
def test_plan_protocol(tmp_path,monkeypatch,answer,blocked):
    s=service(tmp_path)
    def call(raw,kind,prompt,**kw):
        assert 'DECISION_REQUIRED' in prompt and 'Do not ask routine confirmation' in prompt
        return answer
    monkeypatch.setattr(s,'call',call)
    s.preplan(b'raw','task')
    assert s.decision_required is blocked


def test_medium_review_pass_triggers_bounded_correction(tmp_path,monkeypatch):
    s=service(tmp_path)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(svc,'same_files',lambda *a:False)
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':'**[MEDIUM]** test/issue_10.test.js:5\nAdd positive control.\nVERDICT: PASS'})
    revised=tmp_path/'candidate.tar';revised.write_bytes(b'revised')
    def generate(raw,findings):
        assert 'Add positive control' in findings and 'frozen tests' in findings
        return revised
    result=s.after_tests(tmp_path,b'raw',{},generate)
    assert result['candidate']==revised
    assert s.after_tests(tmp_path,b'revised',{},generate)['blocked']=='ecc-review-findings-unresolved'
    assert not svc.actionable_findings('**Medium Issues:** 0\n[LOW] Existing validation', 'review')


def test_native_hook_evidence_does_not_invent_proof(tmp_path):
    folder=tmp_path/('a'*24);folder.mkdir();candidate=folder/'candidate.tar';candidate.write_bytes(b'archive')
    row=generation_evidence(candidate,tmp_path,'development',1,'opencode/big-pickle',True)
    assert row['hooks']=='UNAVAILABLE'
    proof={'export_sha256':hashlib.sha256(b'archive').hexdigest(),'provider_transport':'native-opencode','session':{'http':{'requests':3,'successful':3}},'ecc_native_hooks':{'status':'OBSERVED','calls':{'edit':2,'write':1},'events_sha256':'a'*64,'source_sha256':'b'*64}}
    (folder/'evidence.json').write_text(json.dumps(proof))
    row=generation_evidence(candidate,tmp_path,'tdd-write-tests',2,'opencode/big-pickle',True)
    assert row['hooks']=='OBSERVED' and row['hook_calls']=={'edit':2,'write':1} and row['successful']==3
    assert json.loads((folder/'stage.json').read_text())=={'stage':'tdd-write-tests','order':2}
    candidate.write_bytes(b'bad')
    with pytest.raises(ValueError,match='identity'):
        generation_evidence(candidate,tmp_path,'development',3,'opencode/big-pickle',True)


def test_jest_green_requires_the_frozen_test_file():
    from opencode_pipeline.v2_test_sandbox import jest_required_tests
    paths=('test/issue_10.test.js',)
    assert jest_required_tests('PASS test/issue_10.test.js\nTest Suites: 1 passed, 1 total',paths)
    assert not jest_required_tests('PASS test/todos.test.js\nTest Suites: 1 passed, 1 total',paths)
    assert not jest_required_tests('PASS other/issue_10.test.js\nTest Suites: 1 passed, 1 total',paths)
    assert not jest_required_tests('> jest\nTest Suites: 1 skipped',paths)


def test_audit_summary_proves_overlap_and_distinct_provider_only_from_success():
    from opencode_pipeline.v2_live_evidence import audit_summary
    a={'kind':'review','status':'COMPLETED','model':'opencode/big-pickle','successful':3,'audit_slot':61,'started_ns':10,'ended_ns':40}
    b={'kind':'security','status':'COMPLETED','model':'openrouter/example/free:free','successful':2,'audit_slot':62,'started_ns':20,'ended_ns':50}
    row=audit_summary([a,b])
    assert row['controller_overlap_observed'] and row['providers']==['opencode','openrouter']
    assert not audit_summary([a,b|{'started_ns':41}])['controller_overlap_observed']
    assert audit_summary([a,b|{'status':'UNAVAILABLE'}])['providers']==['opencode']


def test_inconclusive_enabled_audit_blocks(tmp_path,monkeypatch):
    s=service(tmp_path,review_gate=True)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'UNAVAILABLE'})
    assert s.after_tests(tmp_path,b'raw',{},None)['blocked']=='ecc-review-inconclusive'
