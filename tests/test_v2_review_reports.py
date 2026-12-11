import json
import subprocess

from opencode_pipeline import v2_review_reports as reviews
from opencode_pipeline import v2_test_sandbox
from scripts import v2_actions as actions


def test_ecc_review_configs_readonly():
    for role in ('code-reviewer','security-reviewer'):
        cfg = json.loads(reviews.review_config('opencode/big-pickle',role,'Original ECC prompt',20,180))
        assert cfg['default_agent']==role
        assert 'pipeline-edit' not in cfg['agents']
        assert cfg['agents'][role]['system'].startswith('Original ECC prompt')
        assert cfg['agents'][role]['model']=='opencode/big-pickle'
        for tool in ('edit','write','shell'):
            rule={'action':tool,'resource':'*','effect':'deny'}
            assert rule in cfg['permissions'] and rule in cfg['agents'][role]['permissions']
        assert '-opencode.tool.write' in cfg['plugins']


def test_report_trace_is_real_text_only():
    raw=b'{"type":"text","part":{"text":"First finding"}}\n{"type":"tool_use","part":{"tool":"read","input":"PRIVATE"}}\n{"type":"error","secret":"PRIVATE"}\n'
    assert reviews.review_text(raw)=='First finding'
    assert reviews.trace(raw)=='First finding\n[outil: read]'
    assert not reviews.review_text(b'{"type":"tool_use"}')


def test_options_use_v1_precedence():
    cfg=actions.review_options({'ECC_MODEL':'opencode/shared','ECC_MODEL_SECURITY':'opencode/security','ECC_AGENTSHIELD_ENABLED':'false'}, 'opencode/dev')
    assert cfg['review_model']=='opencode/shared' and cfg['security_model']=='opencode/security'
    assert cfg['review'] and cfg['security'] and not cfg['shield']
    assert not actions.review_options({'ECC_ENABLED':'false'},'opencode/dev')['review']


def test_report_logs_notes_and_confidentiality(tmp_path,monkeypatch,capsys):
    def scan(raw,*args,forbidden=()):
        if any(x and x in raw for x in forbidden):
            raise ValueError('secret')
    monkeypatch.setattr(v2_test_sandbox,'scan_output',scan)
    rows,notes=actions.operation_reports({'test_reports':[{'kind':'tests','status':'PASS','exit':0,'text':'PASS 13 tests\n::warning::fake\n##[error]fake'}],
         'review_reports':[{'kind':'review','status':'COMPLETED','text':'private-key'}, {'kind':'security','status':'UNAVAILABLE','reason':'TimeoutExpired'}, {'kind':'shield','status':'DISABLED'}]},tmp_path,tmp_path/'scanner',(b'private-key',))
    assert len(rows)==len(notes)==4
    assert 'PASS 13 tests' in notes[0]
    assert 'private-key' not in str(notes)
    assert 'contrôle de confidentialité' in notes[1]
    assert 'UNAVAILABLE' in notes[2] and 'DISABLED' in notes[3]
    log=capsys.readouterr().out
    assert 'private-key' not in log and '::warning::' not in log and '##[error]' not in log


def test_notes_independent_failures_no_retry():
    calls=[]
    class Api:
        def request(self,path,body):
            calls.append(body['body'])
            if body['body']=='a':
                raise RuntimeError('uncertain')
    assert actions.send_report_notes(Api(),'p/issues/1',['a','b'])=={'posted':1,'expected':2}
    assert calls==['a','b']


def test_phase_log_while_child_runs(tmp_path,monkeypatch,capsys):
    from opencode_pipeline.v2_progress import Progress
    monitor=tmp_path/'monitor'
    def run(args,**kwargs):
        p=Progress(monitor)
        p('DEVELOPMENT')
        p('ECC_REVIEW')
        p('DRAFT_PASS')
        return subprocess.CompletedProcess(args,0,b'{"status":"PASS"}')
    monkeypatch.setattr(actions.subprocess,'run',run)
    assert actions.run_with_progress(['child'],monitor,10).returncode==0
    output=capsys.readouterr().out
    assert output.count('DEVELOPMENT')==1 and 'ECC_REVIEW' in output and 'DRAFT_PASS' in output


def test_reviews_are_advisory_and_use_exact_candidate(tmp_path,monkeypatch):
    import hashlib

    from scripts.ecc_v2_port import real_guidance
    root=tmp_path/'out'
    root.mkdir()
    (root/'candidate').mkdir()
    raw=b'archive'
    calls=[]
    monkeypatch.setattr(reviews,'pack_tree',lambda *a,**k:(raw,{}))
    monkeypatch.setattr(reviews,'load_runtime_manifest',lambda *a:{'images':{}})
    monkeypatch.setattr(reviews,'load_config',lambda *a:{'provider':'opencode','base_url':'https://opencode.ai/inference/openai/v1'})
    monkeypatch.setattr(reviews,'git',lambda *a,**k:b'+change')
    monkeypatch.setattr(real_guidance,'guidance',lambda _,command:{'agent':{'code-review':'code-reviewer','security':'security-reviewer'}[command],'template':'Review $ARGUMENTS','agent_guidance':'original'})
    def one(*a,**kw):
        calls.append((kw['kind'],kw['model'],kw['recipe']['agent']))
        if kw['kind']=='review':
            raise TimeoutError('private')
        return {'kind':'security','status':'COMPLETED','text':'actual review'}
    monkeypatch.setattr(reviews,'review_one',one)
    monkeypatch.setattr(reviews,'shield_one',lambda *a,**k:{'kind':'shield','status':'COMPLETED','text':'actual scan'})
    result={'final_tree_sha256':hashlib.sha256(raw).hexdigest(),'commit_before':'a','commit_after':'b'}
    options=actions.review_options({'ECC_MODEL_SECURITY':'opencode/security'},'opencode/big-pickle')
    rows=reviews.reviews(tmp_path,root,result,root/'lock',root/'seccomp',root/'scanner','x',provider_config=root/'provider',ecc_source=root/'ecc.zip',model='opencode/big-pickle',egress='net',key='provider-secret',gitlab_token='gitlab-secret',options=options)
    assert [r['status'] for r in rows]==['UNAVAILABLE','COMPLETED','COMPLETED']
    assert calls==[('review','opencode/big-pickle','code-reviewer'),('security','opencode/security','security-reviewer')]
    assert 'private' not in str(rows)
    result['final_tree_sha256']='bad'
    calls.clear()
    rows=reviews.reviews(tmp_path,root,result,root/'lock',root/'seccomp',root/'scanner','x',provider_config=root/'provider',ecc_source=root/'ecc.zip',model='opencode/big-pickle',egress='net',key='provider-secret',gitlab_token='gitlab-secret',options=options)
    assert [r['status'] for r in rows]==['UNAVAILABLE']*3 and not calls
