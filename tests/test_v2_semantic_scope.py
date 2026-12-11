"""LIVE #157: behavior scope review and tested-file inventory, offline fixtures."""
import hashlib
import json
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_semantic_scope as scope
from opencode_pipeline.v2_output_guard import file_modes, manifest, validate_archive
from opencode_pipeline.v2_semantic_scope import file_inventory
from tests.test_v2_live_anomalies import service
from tests.test_v2_real_git import candidate, setup
from tests.test_v2_review_policy import archive

BASE={'src/app.js':'function patch(id) { return Number(id); }\n','test/old.test.js':'test old\n'}
GREEN=BASE|{'src/app.js':BASE['src/app.js']+'function remove(id) { return Number(id); }\n','test/delete.test.js':'test new\n'}
BAD=GREEN|{'src/app.js':'function patch(id) { return /^\\d+$/.test(id) ? Number(id) : null; }\nfunction remove(id) { return Number(id); }\n'}


def packet_response(packet,paths,value='PASS',proof='concrete comparison: original behavior unchanged'):
    findings=[]
    for path in paths:
        row={'path':path,'proof':proof}
        if 'changed_files' in packet:
            for side in ('before','after'):
                contents=[r[side] for r in packet['changed_files'] if r['path']==path and r[side] is not None]
                row[side+'_quote']=next((t[:100] for t in contents if t.strip()),contents[0][:100] if contents else None)
        findings.append(row)
    return 'SCOPE_RESULT: '+json.dumps({'verdict':value,'evidence_sha256':scope.digest(scope.encoded(packet)),'findings':findings})


def response(prompt, value='PASS', proof='concrete comparison: original behavior unchanged'):
    example=json.loads(prompt.split('Expected structure: SCOPE_RESULT: ',1)[1].split('\nPacket:',1)[0])
    packet=json.JSONDecoder().raw_decode(prompt.split('\nPacket: ',1)[1])[0]
    return packet_response(packet,[f['path'] for f in example['findings']],value,proof)


def native_row(kind,prompt,value='PASS'):
    return {'kind':kind,'status':'COMPLETED','text':response(prompt,value),'model':'opencode/big-pickle','requests':3,'successful':3}


def state(raw):
    entries=validate_archive(raw)
    return {'manifest':manifest(entries),'modes':file_modes(entries)}


def test_full_differential_preserves_old_and_new_bytes_and_inventory():
    a,b=archive(BASE),archive(BAD)
    objective,packets=scope.scope_plan(a,b)
    rows={r['path']:r for r in packets[0]['changed_files']}
    assert rows['src/app.js']['before']==BASE['src/app.js']
    assert rows['src/app.js']['after']==BAD['src/app.js']
    assert rows['test/delete.test.js']['before'] is None
    assert 'test/old.test.js' not in rows
    binding=scope.plan_binding(a,b,objective,packets,scope.digest(scope.encoded({'task':'Add DELETE only','criteria':['PATCH unchanged']})))
    assert binding['candidate_sha256']==hashlib.sha256(b).hexdigest()
    assert file_inventory(state(a),state(b))=={'added':['test/delete.test.js'],'modified':['src/app.js'],'removed':[],'added_tests':['test/delete.test.js']}


@pytest.mark.parametrize('change',[BASE|{'src/app.js':'x'*200001}, BASE|{'src/app.js':'x\0z'}, {'test/old.test.js':'gone'}])
def test_incomplete_evidence_never_passes(change):
    with pytest.raises(ValueError,match='scope-(evidence-unavailable|objective-violation|segment-budget)'):
        scope.scope_plan(archive(BASE),archive(change))


@pytest.mark.parametrize('answer,expected',[
    ('PASS',None),
    ('FAIL','semantic-scope-out-of-scope'),
    ('MISSING_PATH','semantic-scope-inconclusive'),
    ('VERDICT: PASS','semantic-scope-inconclusive'),
])
def test_scope_gate_runs_after_green_even_when_general_review_passes(tmp_path,monkeypatch,answer,expected):
    s=service(tmp_path,scope_review=True,review_fixes=0)
    s.task='Add DELETE only, preserve PATCH.'
    base=archive(BASE)
    raw=archive(BAD if expected else GREEN)
    (tmp_path/'baseline.tar').write_bytes(base)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'ordinary diff')
    def call(raw,kind,prompt,**kw):
        if kind=='scope_segment':
            assert 'A shared helper' in prompt and 'Tests passing do NOT prove this' in prompt
            assert '"before"' in prompt and '"after"' in prompt and 'Add DELETE only' in prompt
            row=native_row(kind,prompt,answer) if answer in ('PASS','FAIL') else native_row(kind,prompt)
            if answer=='MISSING_PATH':
                obj=json.loads(row['text'].split(': ',1)[1])
                obj['findings']=obj['findings'][1:]
                row['text']='SCOPE_RESULT: '+json.dumps(obj)
            elif answer not in ('PASS','FAIL'):
                row['text']=answer
            return row
        return {'kind':kind,'status':'COMPLETED','text':'VERDICT: PASS'}
    monkeypatch.setattr(s,'call_row',call)
    report={'test_exit':0,'file_inventory':file_inventory(state(base),state(raw))}
    result=s.after_tests(tmp_path,raw,report,lambda *a:pytest.fail('no auto-correction on scope conflict'))
    assert result.get('blocked')==expected
    assert report['scope_review_required']
    assert report['semantic_scope']['candidate_sha256']==hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize('proof_mode',['missing','stale','valid'])
def test_real_git_requires_bound_scope_proof_before_commit(tmp_path,monkeypatch,proof_mode):
    _,oid,out=setup(tmp_path,monkeypatch)
    path=candidate(tmp_path,out)
    monkeypatch.setattr(real,'load_lock',lambda *a:{'images':{}})
    monkeypatch.setattr(real,'Docker',lambda:SimpleNamespace())
    monkeypatch.setattr(real,'run_tests_v2',lambda *a,**kw:SimpleNamespace(exit_code=0))
    contract={'task':'change value','criteria':[]}
    def after(repo,raw,report):
        if proof_mode=='missing':
            return {}
        base=(out/'baseline.tar').read_bytes()
        objective,packets=scope.scope_plan(base,raw)
        binding=scope.plan_binding(base,raw,objective,packets,scope.digest(scope.encoded(contract)))
        if proof_mode=='stale':
            binding['candidate_sha256']='a'*64
        session={'model':'opencode/big-pickle','requests':3,'successful':3}
        report['semantic_scope']={'status':'PASS',**binding,**session,'synthesis_sha256':None}
        packet=packets[0]
        sha=scope.digest(scope.encoded(packet))
        text=packet_response(packet,scope.packet_paths(packet),proof='original value changed within task')
        segment={'kind':'scope_segment','status':'COMPLETED','verdict':'PASS','packet_sha256':sha,'text':text,**binding,**session}
        aggregate={'kind':'scope_review','status':'COMPLETED','verdict':'PASS',**binding,**session,'synthesis_sha256':None}
        return {'reports':[segment,aggregate]}
    result=real.qualify(out,path,('app.py',),out/'lock',out/'seccomp',out/'scanner','a'*64,
                        scope_review_required=True,scope_contract=contract,after_tests=after)
    assert result['status']==('PASS' if proof_mode=='valid' else 'BLOCKED')
    assert result['file_inventory']=={'added':[],'modified':['app.py'],'removed':[],'added_tests':[]}
    if proof_mode!='valid':
        assert result['reason']=='semantic-scope-proof-missing'
        assert real.git(out/'candidate','rev-parse','HEAD').decode().strip()==oid


def test_new_scope_inconclusive_checkpoint_only_not_real_scope_violation():
    from opencode_pipeline.v2_acceptance_resume import TDD, eligible
    common={'status':'BLOCKED','test_exit':0,'tdd_status':TDD,'published':False,'commit_after':None}
    assert eligible(common|{'reason':'semantic-scope-inconclusive'})
    assert not eligible(common|{'reason':'semantic-scope-out-of-scope'})
    assert not eligible(common|{'reason':'semantic-scope-evidence-unavailable'})


def test_file_inventory_distinguishes_mode_and_additions():
    b={'manifest':{'app.py':'a','old.py':'b'},'modes':{'app.py':0o644,'old.py':0o644}}
    f={'manifest':{'app.py':'a','tests/test_new.py':'c'},'modes':{'app.py':0o755,'tests/test_new.py':0o644}}
    assert file_inventory(b,f)=={'added':['tests/test_new.py'],'modified':['app.py'],'removed':['old.py'],'added_tests':['tests/test_new.py']}


def test_actions_separate_planned_from_actual_paths_and_scan(tmp_path,monkeypatch):
    from opencode_pipeline import v2_test_sandbox
    from scripts.v2_actions import report_file_inventory
    seen=[]
    monkeypatch.setattr(v2_test_sandbox,'scan_output',lambda raw,*a,**k:seen.append(raw))
    report={'new_files':['test/issue_157.test.js']}
    inventory={'added':['test/delete.test.js'],'modified':['src/app.js'],'removed':[],'added_tests':['test/delete.test.js']}
    report_file_inventory({'file_inventory':inventory},report,tmp_path/'scanner',())
    assert report['planned_new_files']==report['new_files']==['test/issue_157.test.js']
    assert report['actual_new_files']==['test/delete.test.js']
    assert report['actual_file_inventory']==inventory and len(seen)==1
    assert report['file_inventory_status']=='VERIFIED_TESTED_CANDIDATE'


@pytest.mark.parametrize('case',['secret','wrong-test-list','unsafe-path','absent'])
def test_actions_dont_publish_unverified_inventory(tmp_path,monkeypatch,case):
    from opencode_pipeline import v2_test_sandbox
    from scripts.v2_actions import report_file_inventory
    def scan(*a,**k):
        if case=='secret':
            raise ValueError('secret')
    monkeypatch.setattr(v2_test_sandbox,'scan_output',scan)
    inv={'added':['tests/test_feature.py'],'modified':['app.py'],'removed':[],'added_tests':['tests/test_feature.py']}
    if case=='wrong-test-list':
        inv['added_tests']=[]
    if case=='unsafe-path':
        inv['added']=['../secret']
        inv['added_tests']=[]
    report={}
    report_file_inventory({} if case=='absent' else {'file_inventory':inv},report,tmp_path/'scanner',())
    assert report['file_inventory_status']=='UNAVAILABLE' and 'actual_file_inventory' not in report
