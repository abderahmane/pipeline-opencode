"""V2 scope v2: deterministic evidence, bounded format retry, large changes."""
import copy
import hashlib
import json

import pytest

from opencode_pipeline import acceptance
from opencode_pipeline import v2_response_protocol as protocol
from opencode_pipeline import v2_semantic_scope as scope
from opencode_pipeline.v2_new_files import archive_entries
from opencode_pipeline.v2_output_guard import Entry
from tests.test_v2_live_anomalies import service
from tests.test_v2_review_policy import archive
from tests.test_v2_semantic_scope import (
    BAD,
    BASE,
    GREEN,
    native_row,
    packet_response,
)


def large_change():
    before='// caractères arabes العربية, français é, emoji 🌍, quote " \\ \r\n'*400
    after=before+'function newRoute() { return "added"; }\n'
    return archive({'src/app.js':before}),archive({'src/app.js':after,'test/new.test.js':'test new'}),before,after


def test_segmented_coverage_preserves_exact_unicode_and_crlf():
    a,b,before,after=large_change()
    objective,packets=scope.scope_plan(a,b,'ADDITIVE_ONLY')
    assert 1<len(packets)<=scope.MAX_SCOPE_SEGMENTS
    assert sum(len(scope.encoded(p)) for p in packets)>24000
    assert all(len(scope.encoded(p))<=24000 for p in packets)
    for side,text in [('before',before),('after',after)]:
        parts=[r for p in packets for r in p['changed_files'] if r['path']=='src/app.js' and r[side] is not None]
        reconstructed=b''
        for part in parts:
            assert part[side+'_offset']==len(reconstructed)
            reconstructed+=part[side].encode('utf-8')
        assert reconstructed==text.encode('utf-8')
    assert objective['files'][0]['original_lines_retained'] is True
    assert objective['files'][0]['after_sha256']==hashlib.sha256(after.encode()).hexdigest()
    assert scope.scope_plan(a,b,'ADDITIVE_ONLY')==(objective,packets)


def test_multi_file_total_above_old_limit():
    a=archive({'a.py':'x=1\n','b.py':'y=2\n'})
    b=archive({'a.py':'x=1\n'+'# line a\n'*1800,'b.py':'y=2\n'+'# line b\n'*1800})
    objective,packets=scope.scope_plan(a,b)
    assert len(packets)>1 and {f['path'] for f in objective['files']}=={'a.py','b.py'}


def test_large_single_line_no_truncation():
    before='a'*22000
    after=before+'b'*9000
    a,b=archive({'a.js':before}),archive({'a.js':after})
    _,packets=scope.scope_plan(a,b)
    assert len(packets)>1
    assert ''.join(r['after'] for p in packets for r in p['changed_files'] if r['after'] is not None)==after


@pytest.mark.parametrize('value', ['x'*200000,'\x00abc'])
def test_inadmissible_large_or_binary_evidence_blocks(value):
    with pytest.raises(ValueError):
        scope.scope_plan(archive({'a.py':'a'}),archive({'a.py':value}))


@pytest.mark.parametrize('after',[BAD,BASE|{'test/old.test.js':'changed'}, {'src/app.js':'only source'}])
def test_strict_additive_policy_blocks_source_replacement_and_protected_changes(after):
    with pytest.raises(ValueError,match='scope-objective-violation'):
        scope.scope_plan(archive(BASE),archive(after),'ADDITIVE_ONLY')


def test_deterministic_additive_policy_rejects_issue_157_patch_regression():
    obj,packets=scope.scope_plan(archive(BASE),archive(GREEN),'ADDITIVE_ONLY')
    assert obj['files'][0]['original_lines_retained'] is True
    assert scope.additive_policy('## Prompt\nV2_SCOPE_POLICY: ADDITIVE_ONLY\nAdd route')=='ADDITIVE_ONLY'
    assert scope.additive_policy('Do not modify routes')=='DIFFERENTIAL'
    with pytest.raises(ValueError,match='scope-objective-violation'):
        scope.scope_plan(archive(BASE),archive(BAD),'ADDITIVE_ONLY')
    assert not scope.scope_plan(archive(BASE),archive(BAD))[0]['files'][0]['original_lines_retained']


def test_mode_changes_block_without_model():
    a=archive_entries((Entry('a.py',0o644,b'print(1)'),))
    b=archive_entries((Entry('a.py',0o755,b'print(1)'),))
    with pytest.raises(ValueError,match='scope-objective-violation'):
        scope.scope_plan(a,b)


def test_objective_failure_never_calls_agent(tmp_path,monkeypatch):
    s=service(tmp_path,scope_review=True)
    s.task='V2_SCOPE_POLICY: ADDITIVE_ONLY\nAdd DELETE'
    (tmp_path/'baseline.tar').write_bytes(archive(BASE))
    monkeypatch.setattr(s,'call_row',lambda *a,**k:pytest.fail('objective failure must not call model'))
    assert s.review_scope(archive(BAD),{})['blocked']=='semantic-scope-out-of-scope'


@pytest.mark.parametrize('wrap',[lambda x:x,lambda x:'```json\n'+x+'\n```',lambda x:'SCOPE_RESULT: '+x,
                               lambda x:'**SCOPE_RESULT:**\n```json\n'+x+'\n```',lambda x:'### SCOPE_RESULT:\n'+x])
def test_scope_json_accepts_formatting_not_semantic_changes(wrap):
    a,b=archive(BASE),archive(GREEN)
    _,packets=scope.scope_plan(a,b)
    packet=packets[0]
    sha=scope.digest(scope.encoded(packet))
    value=json.loads(packet_response(packet,scope.packet_paths(packet)).split(': ',1)[1])
    assert scope.structured_verdict(wrap(json.dumps(value,indent=2)),sha,scope.packet_paths(packet),packet)[0]=='PASS'


@pytest.mark.parametrize('mutation',['wrong_digest','missing_path','duplicate_path','invented_quote','placeholder','duplicate_key','negative_verdict','negative_decision','quoted_duplicate','extra_object','trailing','wrong_side'])
def test_invalid_or_conflicting_scope_proof_blocks(mutation):
    _,packets=scope.scope_plan(archive(BASE),archive(GREEN))
    packet=packets[0]
    sha=scope.digest(scope.encoded(packet))
    paths=scope.packet_paths(packet)
    value=json.loads(packet_response(packet,paths).split(': ',1)[1])
    prefix=''
    suffix=''
    if mutation=='wrong_digest':
        value['evidence_sha256']='0'*64
    elif mutation=='missing_path':
        value['findings'].pop()
    elif mutation=='duplicate_path':
        value['findings'].append(copy.deepcopy(value['findings'][0]))
    elif mutation=='invented_quote':
        value['findings'][0]['before_quote']='invented code not in source'
    elif mutation=='placeholder':
        value['findings'][0]['proof']='concrete original/candidate comparison'
    elif mutation=='wrong_side':
        value['findings'][-1]['before_quote']='invented baseline for new file'
    elif mutation=='negative_verdict':
        prefix='VERDICT: FAIL\n'
    elif mutation=='negative_decision':
        prefix='Decision: REJECT\n'
    elif mutation=='quoted_duplicate':
        prefix='> SCOPE_RESULT: {"verdict":"FAIL"}\n'
    elif mutation=='extra_object':
        suffix='\n{}'
    elif mutation=='trailing':
        suffix='\nAdditional analysis'
    text=prefix+'SCOPE_RESULT: '+json.dumps(value)+suffix
    if mutation=='duplicate_key':
        text=text.replace('"verdict": "PASS"','"verdict": "FAIL", "verdict": "PASS"')
    assert scope.structured_verdict(text,sha,paths,packet)[0]!='PASS'


@pytest.mark.parametrize('case',['success','missing_segment','stale_segment','missing_synthesis','bad_synthesis','wrong_contract','wrong_count','wrong_model','invented_segment_quote'])
def test_complete_scope_proof_recomputed_at_commit(tmp_path,monkeypatch,case):
    a,b,_,_=large_change()
    s=service(tmp_path,scope_review=True)
    s.task='V2_SCOPE_POLICY: ADDITIVE_ONLY\nAdd new route.'
    (tmp_path/'baseline.tar').write_bytes(a)
    monkeypatch.setattr(s,'call_row',lambda raw,kind,prompt,**k:native_row(kind,prompt))
    report={}
    assert s.review_scope(b,report) is None
    proof=copy.deepcopy(report['semantic_scope'])
    rows=copy.deepcopy(s.rows)
    assert len(proof['segment_sha256'])>1
    assert proof['synthesis_sha256']
    if case=='missing_segment':
        rows.pop(0)
    elif case=='stale_segment':
        rows[0]['candidate_sha256']='0'*64
    elif case=='missing_synthesis':
        rows=[r for r in rows if r['kind']!='scope_synthesis']
    elif case=='bad_synthesis':
        rows[-2]['text']='VERDICT: PASS'
    elif case=='wrong_contract':
        proof['contract_sha256']='0'*64
    elif case=='wrong_count':
        proof['requests']+=1
    elif case=='wrong_model':
        rows[0]['model']='opencode/different'
    elif case=='invented_segment_quote':
        obj=json.loads(rows[0]['text'].split(': ',1)[1])
        obj['findings'][0]['before_quote']='does not appear in the code'
        rows[0]['text']='SCOPE_RESULT: '+json.dumps(obj)
    assert scope.verify_scope(a,b,proof,rows)==(case=='success')


@pytest.mark.parametrize('outcome',['format','explicit_failure','malformed','contradiction','unavailable'])
def test_scope_format_retry_is_bounded_and_cannot_override_negative(tmp_path,monkeypatch,outcome):
    s=service(tmp_path,scope_review=True)
    s.task='Add route.'
    a,b=archive(BASE),archive(GREEN)
    (tmp_path/'baseline.tar').write_bytes(a)
    calls=[]
    def call(raw,kind,prompt,**kwargs):
        calls.append(prompt)
        row=native_row(kind,prompt)
        if len(calls)==1:
            if outcome=='format':
                row['text']='Decision: APPROVE. No critical issues.'
            elif outcome=='explicit_failure':
                row['text']='Decision: REJECT'
            elif outcome=='malformed':
                row['text']='SCOPE_RESULT: {"verdict":"FAIL"'
            elif outcome=='contradiction':
                row['text']='VERDICT: FAIL\n'+row['text']
            elif outcome=='unavailable':
                row['status']='UNAVAILABLE'
        return row
    monkeypatch.setattr(s,'call_row',call)
    report={}
    result=s.review_scope(b,report)
    if outcome=='format':
        assert result is None and len(calls)==2 and 'FORMAT RETRY' in calls[-1]
        assert scope.verify_scope(a,b,report['semantic_scope'],s.rows)
        assert sum(r['kind']=='scope_format_retry' for r in s.rows)==1
    else:
        assert result['blocked'] and len(calls)==1


def test_bound_explicit_fail_stays_fail_even_when_quote_missing():
    _,packets=scope.scope_plan(archive(BASE),archive(GREEN))
    packet=packets[0]
    sha=scope.digest(scope.encoded(packet))
    text='SCOPE_RESULT: '+json.dumps({'verdict':'FAIL','evidence_sha256':sha,'findings':[]})
    assert scope.structured_verdict(text,sha,scope.packet_paths(packet),packet)[0]=='FAIL'


@pytest.mark.parametrize('kind',['standalone','multiline','fenced','bold','duplicate_id','unknown_id','duplicate_key','negative','missing','trailing'])
def test_acceptance_protocol_keeps_exact_ids_and_proofs(kind):
    c=[acceptance.Criterion(158,1,'route'),acceptance.Criterion(158,2,'tests')]
    obj={'criteres':[{'id':x.cid,'statut':'met','preuve':'verified against source'} for x in c]}
    if kind=='duplicate_id':
        obj['criteres'].append(copy.deepcopy(obj['criteres'][0]))
    elif kind=='unknown_id':
        obj['criteres'][0]['id']='158.99'
    elif kind=='missing':
        obj['criteres'].pop()
    text=json.dumps(obj,indent=2)
    if kind=='fenced':
        text='```json\n'+text+'\n```'
    elif kind=='bold':
        text='**VERDICT_CRITERES:** '+text
    elif kind=='multiline':
        text='VERDICT_CRITERES:\n'+text
    elif kind=='duplicate_key':
        text=text.replace('"statut": "met"','"statut": "unmet", "statut": "met"')
    elif kind=='negative':
        text='VERDICT: FAIL\nVERDICT_CRITERES: '+text
    elif kind=='trailing':
        text+='\n{}'
    parsed=protocol.acceptance_verdict(text,c)
    assert (parsed is not None)==(kind in ('standalone','multiline','fenced','bold'))


def test_acceptance_retries_format_only_once(tmp_path,monkeypatch):
    s=service(tmp_path)
    c=[acceptance.Criterion(158,1,'route')]
    calls=[]
    def call(raw,kind,prompt,**kw):
        calls.append(prompt)
        return 'Decision: APPROVE' if len(calls)==1 else '{"criteres":[{"id":"158.1","statut":"met","preuve":"source line"}]}'
    monkeypatch.setattr(s,'call',call)
    assert s.acceptance_call(b'archive','acceptance','criteria',c)[0].status=='met'
    assert len(calls)==2


@pytest.mark.parametrize('text,expected',[('## **PLAN_READY**','PLAN_READY'),('`PLAN_READY`','PLAN_READY'),
    ('PLAN_READY\n### DECISION_REQUIRED: conflict','DECISION_REQUIRED'),('WAITING FOR CONFIRMATION','DECISION_REQUIRED'),
    ('PLAN_READY\nPLAN_READY','UNVERIFIABLE'),('Plan is ready','UNVERIFIABLE')])
def test_plan_marker_markdown_and_decision_priority(text,expected):
    assert protocol.plan_status(text)==expected


@pytest.mark.parametrize('kind',['format','negative','hard','advisory','missing_twice'])
def test_general_review_format_retry_preserves_negative_findings(tmp_path,monkeypatch,kind):
    from opencode_pipeline import v2_phase_services as svc
    s=service(tmp_path,review_gate=True,review_fixes=0)
    calls=[]
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    def call(raw,role,prompt,**kw):
        calls.append(prompt)
        text='Decision: APPROVE'
        if kind=='negative':
            text='VERDICT: FAIL'
        if kind=='hard':
            text='[HIGH] [IN_SCOPE] [BLOCKING] actual finding'
        if kind=='advisory':
            text='[MEDIUM] [IN_SCOPE] [ADVISORY] actual finding'
        if kind=='format' and len(calls)>1:
            text='VERDICT: PASS'
        return {'kind':role,'status':'COMPLETED','text':text}
    monkeypatch.setattr(s,'call_row',call)
    result=s.after_tests(tmp_path,b'archive',{},None)
    if kind=='format':
        assert not result.get('blocked') and len(calls)==2
        assert result['reports'][0]['kind']=='review_format_retry'
    else:
        assert result['blocked'] and len(calls)==(2 if kind=='missing_twice' else 1)


def test_explicit_negative_decision_cannot_be_overridden():
    from opencode_pipeline.v2_review_policy import classify
    assert classify('Decision: REJECT\nVERDICT: PASS','review').blocking
    assert not protocol.may_retry_format('Decision: APPROVE\n[LOW] Actual defect','SCOPE_RESULT')


@pytest.mark.parametrize('policy',['DIFFERENTIAL','ADDITIVE_ONLY'])
def test_actions_final_gate_summary_handles_real_scope_aggregate(tmp_path,monkeypatch,policy):
    from scripts.v2_actions import final_gate_statuses
    s=service(tmp_path,scope_review=True)
    s.task=('V2_SCOPE_POLICY: ADDITIVE_ONLY\n' if policy=='ADDITIVE_ONLY' else '')+'Add route.'
    (tmp_path/'baseline.tar').write_bytes(archive(BASE))
    monkeypatch.setattr(s,'call_row',lambda raw,kind,prompt,**k:native_row(kind,prompt))
    report={}
    assert s.review_scope(archive(GREEN),report) is None
    assert report['semantic_scope']['policy']==policy
    assert final_gate_statuses(s.rows)=={'scope_review':'PASS'}
    s.rows[-1]['verdict']='UNVERIFIABLE'
    assert final_gate_statuses(s.rows)=={'scope_review':'NOT_PASS'}
    assert final_gate_statuses([{'kind':'review','status':'COMPLETED','verdict':'PASS','policy':'invalid'}])=={'review':'NOT_PASS'}
