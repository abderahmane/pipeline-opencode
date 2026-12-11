"""Regression for LIVE #157: scoped review, process evidence and safe diagnostics."""
import json

import pytest

from opencode_pipeline import acceptance
from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_review_policy as policy
from opencode_pipeline.v2_new_files import archive_entries
from opencode_pipeline.v2_output_guard import Entry
from tests.test_v2_live_anomalies import service


def archive(files):
    return archive_entries(tuple(Entry(path,0o644,value.encode()) for path,value in files.items()))


def snapshots():
    base={'src/app.js':'function patch() { return 404; }\nfunction post() { return 200; }\n','test/old.test.js':'old tests\n'}
    green=base|{'src/app.js':base['src/app.js']+'function remove() { return 204; }\n','test/new.test.js':'frozen test\n'}
    return base,green


@pytest.mark.parametrize('text,blocking,fixable',[
    ('- [MEDIUM] test/new.test.js:4\nTiming concern\nVERDICT: PASS',False,0),
    ('**[MEDIUM]** [OUT_OF_SCOPE] [ADVISORY] src/app.js:1\nDebt\nVERDICT: PASS',False,0),
    ('[MEDIUM] [IN_SCOPE] [ADVISORY] src/app.js:3\nImprove docs\nVERDICT: PASS',False,1),
    ('[MEDIUM] [IN_SCOPE] [BLOCKING] src/app.js:3\nBroken contract\nVERDICT: FAIL',True,1),
    ('[HIGH] [OUT_OF_SCOPE] [ADVISORY] src/app.js:3\nSecurity defect\nVERDICT: PASS',True,0),
    ('[CRITICAL] [IN_SCOPE] [BLOCKING] src/app.js:3\nSecret\nVERDICT: PASS',True,1),
    ('**Critical Issues:** 1\nVERDICT: PASS',True,0),
    ('VERDICT: FAIL',True,0),
    ('**[MEDIUM]** [IN_SCOPE] [BLOCKING] [ADVISORY] src/app.js:3\nVERDICT: PASS',True,1),
    ('**Medium Issues:** 4\n**High Issues:** 0\nVERDICT: PASS',False,0),
])
def test_policy(text,blocking,fixable):
    result=policy.classify(text,'review')
    assert result.blocking is blocking and len(result.fixable)==fixable


def test_security_advisory_medium_does_not_auto_edit():
    result=policy.classify('[MEDIUM] [IN_SCOPE] [ADVISORY] src/app.js:3\nVERDICT: PASS','security')
    assert not result.blocking and not result.fixable


@pytest.mark.parametrize('change,allowed',[
    ({'src/app.js':'function patch() { return 404; }\nfunction post() { return 200; }\nfunction remove() { return 400; }\n'},True),
    ({'test/extra.test.js':'extra assertions\n'},True),
    ({'src/app.js':'function patch() { return 400; }\nfunction post() { return 200; }\nfunction remove() { return 204; }\n'},False),
    ({'src/app.js':'function patch() { return 404; }\n// injected in existing block\nfunction post() { return 200; }\nfunction remove() { return 204; }\n'},False),
    ({'test/new.test.js':'weakened frozen test\n'},False),
    ({'test/old.test.js':'weakened old test\n'},False),
    ({'src/new.js':'scope expansion\n'},False),
])
def test_scope(change,allowed):
    base,green=snapshots()
    args=(archive(base),archive(green),archive(green|change))
    if allowed:
        policy.check_correction_scope(*args)
    else:
        with pytest.raises(ValueError,match='review-correction-out-of-scope'):
            policy.check_correction_scope(*args)


def test_medium_scoped_fix_then_residual_advice_is_not_blocking(tmp_path,monkeypatch):
    s=service(tmp_path)
    base,green=snapshots()
    (tmp_path/'baseline.tar').write_bytes(archive(base))
    revised=tmp_path/'candidate.tar'
    revised.write_bytes(archive(green|{'test/extra.test.js':'extra\n'}))
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':'[MEDIUM] [IN_SCOPE] [ADVISORY] src/app.js:3\nAdd supplementary test\nVERDICT: PASS'})
    result=s.after_tests(tmp_path,archive(green),{},lambda *a:revised)
    assert result['candidate']==revised
    result=s.after_tests(tmp_path,revised.read_bytes(),{},lambda *a:pytest.fail('budget exhausted'))
    assert not result.get('candidate') and not result.get('blocked')


@pytest.mark.parametrize('blocking',[False,True])
def test_scope_expansion_is_refused_without_publishing_bad_candidate(tmp_path,monkeypatch,blocking):
    s=service(tmp_path)
    base,green=snapshots()
    (tmp_path/'baseline.tar').write_bytes(archive(base))
    revised=tmp_path/'candidate.tar'
    revised.write_bytes(archive(green|{'src/app.js':green['src/app.js'].replace('patch() { return 404','patch() { return 400')}))
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    finding='[HIGH] [IN_SCOPE] [BLOCKING] src/app.js:3\nVERDICT: FAIL' if blocking else '[MEDIUM] [IN_SCOPE] [ADVISORY] src/app.js:3\nVERDICT: PASS'
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':finding})
    result=s.after_tests(tmp_path,archive(green),{},lambda *a:revised)
    assert not result.get('candidate')
    assert bool(result.get('blocked')) is blocking
    assert result['reports'][-1]['reason']=='review-correction-out-of-scope'


@pytest.mark.parametrize('shield_verdict,expected',[('PASS','ecc-review-findings-unresolved'),('FAIL','agentshield-findings-or-unavailable')])
def test_shield_runs_on_blocked_review(tmp_path,monkeypatch,shield_verdict,expected):
    s=service(tmp_path,shield=True,seconds=10)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':'[HIGH] existing issue\nVERDICT: FAIL'})
    monkeypatch.setattr(svc,'shield_one',lambda *a,**k:{'kind':'shield','status':'COMPLETED','verdict':shield_verdict})
    row=s.after_tests(tmp_path,b'raw',{},None)
    assert row['blocked']==expected and row['reports'][-1]['kind']=='shield'


def test_controller_criteria_and_bounded_batches(tmp_path,monkeypatch):
    s=service(tmp_path,acceptance=True,security=True,shield=True,seconds=10)
    s.criteria=[acceptance.Criterion(157,i+1,t) for i,t in enumerate(['HTTP '+str(i) for i in range(9)]+['Cycle TDD RED → GREEN → REFACTOR démontré.','Tous les tests réussissent après implémentation.','Revues ECC et AgentShield exécutés.'])]
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(svc,'shield_one',lambda *a,**k:{'kind':'shield','status':'COMPLETED','verdict':'PASS'})
    def call_row(raw,kind,prompt,**kw):
        return {'kind':kind,'status':'COMPLETED','text':'VERDICT: PASS'}
    monkeypatch.setattr(s,'call_row',call_row)
    batches=[]
    def call(raw,kind,prompt,**kw):
        import re
        ids=re.findall(r'^\[(157\.\d+)\]',prompt,re.M)
        batches.append(ids)
        return 'VERDICT_CRITERES: '+json.dumps({'criteres':[{'id':cid,'statut':'met','preuve':'source line'} for cid in ids]})
    monkeypatch.setattr(s,'call',call)
    report={'tdd_status':'RED_GREEN_REFACTOR_OBSERVED','test_exit':0,'test_reports':[{'kind':'tests','exit':0}]}
    result=s.after_tests(tmp_path,b'raw',report,None)
    assert not result.get('blocked') and [len(b) for b in batches]==[4,4,1]
    controller=next(r for r in result['reports'] if r['kind']=='acceptance_controller')
    assert controller['status']=='PASS'
    assert sum(r['source']=='controller' for r in json.loads(controller['text']))==3
    report['tdd_status']='RED_OBSERVED'
    assert s.after_tests(tmp_path,b'raw',report,None)['blocked']=='acceptance-process-not-proven'


def test_invalid_acceptance_cannot_silently_pass(tmp_path,monkeypatch):
    s=service(tmp_path,acceptance=True)
    s.criteria=[acceptance.Criterion(157,1,'HTTP 204')]
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':'VERDICT: PASS'})
    monkeypatch.setattr(s,'call',lambda *a,**k:'VERDICT_CRITERES: {"criteres":[')
    assert s.after_tests(tmp_path,b'raw',{},None)['blocked']=='acceptance-verdict-incomplete'


def test_exhausted_acceptance_correction_is_blocking(tmp_path,monkeypatch):
    s=service(tmp_path,acceptance=True,acceptance_fixes=0)
    s.criteria=[acceptance.Criterion(157,1,'HTTP 204')]
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':'VERDICT: PASS'})
    monkeypatch.setattr(s,'call',lambda *a,**k:'VERDICT_CRITERES: '+json.dumps({'criteres':[{'id':'157.1','statut':'unmet','preuve':'route absente'}]}))
    row=s.after_tests(tmp_path,b'raw',{},None)
    assert row['blocked']=='acceptance-findings-unresolved'
    assert row['reports'][-1]['status']=='FAIL'


def test_missing_enabled_agentshield_blocks(tmp_path,monkeypatch):
    s=service(tmp_path,shield=True,seconds=10)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(s,'call_row',lambda *a,**k:{'kind':'review','status':'COMPLETED','text':'VERDICT: PASS'})
    monkeypatch.setattr(svc,'shield_one',lambda *a,**k:{'kind':'shield','status':'UNAVAILABLE'})
    assert s.after_tests(tmp_path,b'raw',{},None)['blocked']=='agentshield-findings-or-unavailable'


def test_report_long_lines_are_split_without_losing_tail(tmp_path,monkeypatch,capsys):
    from opencode_pipeline import v2_test_sandbox
    from scripts import v2_actions
    monkeypatch.setattr(v2_test_sandbox,'scan_output',lambda *a,**k:None)
    text='x'*3500+'FINAL_TAIL'
    v2_actions.operation_reports({'review_reports':[{'kind':'review','status':'COMPLETED','text':text}]},tmp_path,tmp_path/'scanner',())
    lines=capsys.readouterr().out.splitlines()
    assert max(map(len,lines)) < 1000
    assert lines[-1].endswith('FINAL_TAIL')


def test_short_result_reason_written_before_long_json(tmp_path,monkeypatch,capsys):
    from scripts import v2_actions
    monkeypatch.setenv('RUNNER_TEMP',str(tmp_path))
    monkeypatch.setenv('GITLAB_TOKEN','test-gitlab-credential')
    monkeypatch.setenv('OPENCODE_RUNTIME','v2')
    monkeypatch.setattr(v2_actions,'dispatch',lambda env,temp,report,*a:report.update(status='BLOCKED',reason='ecc-review-findings-unresolved', tdd_status='RED_GREEN_REFACTOR_OBSERVED',long='x'*5000))
    import os
    original_umask=os.umask(0o022)
    try:
        assert v2_actions.main()==1
    finally:
        os.umask(original_umask)
    output=capsys.readouterr().out
    assert 'RESULT V2 | reason = "ecc-review-findings-unresolved"' in output
    assert 'RESULT V2 | tdd_status = "RED_GREEN_REFACTOR_OBSERVED"' in output
    assert json.loads((tmp_path/'pipeline-v2-summary.json').read_text())['long']=='x'*5000
