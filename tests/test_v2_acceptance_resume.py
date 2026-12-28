"""Acceptance recovery: real Git and test fixtures; fake Docker/provider only."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from opencode_pipeline import v2_acceptance_resume as resume
from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_real_flow as flow
from opencode_pipeline import v2_real_git as real
from opencode_pipeline import v2_staging
from opencode_pipeline import v2_tdd as tdd
from opencode_pipeline.v2_issue_criteria import criteria
from opencode_pipeline.v2_new_files import archive_entries
from opencode_pipeline.v2_output_guard import Entry, validate_archive
from opencode_pipeline.v2_recovery import durable
from scripts import v2_checkpoint_transport as transport
from tests.test_v2_real_git import setup


def fixture_tests(repo, profile, timeout, **kw):
    # Only this test's synthetic app and unittest fixture are executed locally.
    # Production always calls the existing Docker test sandbox.
    pattern = 'test_app.py' if kw.get('omit_new_tests') else 'test_*.py'
    p = subprocess.run([sys.executable,'-m','unittest','discover','-s','tests','-p',pattern,'-v'],
        cwd=repo,env=os.environ | {'PYTHONDONTWRITEBYTECODE':'1'},capture_output=True,text=True,timeout=10)
    return SimpleNamespace(exit_code=p.returncode,stdout=p.stdout,stderr=p.stderr)


@pytest.fixture
def blocked(tmp_path, monkeypatch):
    source, oid, old = setup(tmp_path,monkeypatch)
    baseline=(old/'baseline.tar').read_bytes()
    issue={'project':'team/tasks','iid':7,'author':'trusted','title':'Feature',
           'description':"## Description\nImplement value 2\n## **Critères d'acceptation**\n- value 2",'updated_at':'first'}
    bind=resume.identity('https://gitlab.example','team/code','main',issue,oid,'python-unittest',('app.py',),())
    for mod in (real,flow):
        monkeypatch.setattr(mod,'load_runtime_manifest',lambda *a:{'images':{}})
        monkeypatch.setattr(mod,'Docker',lambda:SimpleNamespace())
    monkeypatch.setattr(v2_staging,'scan_archive',lambda *a:{'status':'PASS'})
    monkeypatch.setattr('opencode_pipeline.v2_test_sandbox.scan_archive',lambda *a:{'status':'PASS'})
    monkeypatch.setattr(real,'run_tests_v2',fixture_tests)
    monkeypatch.setattr(tdd,'run_tests_v2',fixture_tests)
    test=b'import unittest\nfrom app import value\nclass Feature(unittest.TestCase):\n def test_new_value(self): self.assertEqual(value, 2)\n'
    frozen={'tests/test_feature.py':hashlib.sha256(test).hexdigest()}
    entries=tuple(Entry(e.name,e.mode,b'value = 2\n') if e.name=='app.py' else e for e in validate_archive(baseline))
    raw=archive_entries(entries+(Entry('tests/test_feature.py',0o644,test),))
    candidate=tmp_path/'candidate.tar'
    durable(candidate,raw)
    # Real RED is observed on the original commit before the blocked run.
    red_raw=resume.frozen_snapshot(baseline,raw,frozen,'python-unittest')
    actual,rows,status=tdd.red(source,oid,old,red_raw,json.loads((old/'admission.json').read_text())['baseline'],
        'python-unittest',10,SimpleNamespace(),{},old/'seccomp',old/'scanner','a'*64,None)
    assert status=='RED_OBSERVED' and actual==frozen and [r['exit'] for r in rows]==[0,1]
    def block(repo,raw,report):
        report['tdd_status']=resume.TDD
        return {'blocked':'acceptance-scope-decision-required','reports':[{'kind':'acceptance_controller','status':'FAIL'}]}
    report=real.qualify(old,candidate,('app.py',),old/'lock',old/'seccomp',old/'scanner','a'*64,
        native_dynamic=True,runtime_unqualified=True,frozen_tests=frozen,after_tests=block)
    assert report['status']=='BLOCKED' and report['test_exit']==0 and report['commit_after'] is None
    assert resume.save(old,report|{'tdd_frozen_tests':frozen},bind,True)
    assert real.git(old/'candidate','rev-parse','HEAD').decode().strip()==oid
    assert (old/resume.CANDIDATE).read_bytes()==raw
    return SimpleNamespace(source=source,oid=oid,old=old,baseline=baseline,raw=raw,bind=bind,issue=issue,frozen=frozen)


@pytest.fixture
def checkpoint(tmp_path):
    # Fast data-only fixture for binding, permissions and crypto adversarial
    # cases. The two end-to-end tests above use the real Git/test workflow.
    old=tmp_path/'old'
    old.mkdir(mode=0o700)
    test=b'import unittest\nfrom app import value\nclass Feature(unittest.TestCase):\n def test_new_value(self): self.assertEqual(value, 2)\n'
    frozen={'tests/test_feature.py':hashlib.sha256(test).hexdigest()}
    baseline=archive_entries((Entry('app.py',0o644,b'value = 1\n'),Entry('tests/test_app.py',0o644,b'pass\n')))
    raw=archive_entries((Entry('app.py',0o644,b'value = 2\n'),Entry('tests/test_app.py',0o644,b'pass\n'),Entry('tests/test_feature.py',0o644,test)))
    issue={'project':'team/tasks','iid':7,'author':'trusted','title':'Feature','description':"## Description\nImplement value 2\n## **Critères d'acceptation**\n- value 2",'updated_at':'first'}
    oid='a'*40
    bind=resume.identity('https://gitlab.example','team/code','main',issue,oid,'python-unittest',('app.py',),())
    durable(old/'baseline.tar',baseline)
    durable(old/resume.CANDIDATE,raw)
    report={'status':'BLOCKED','reason':'acceptance-scope-decision-required','test_exit':0,'tdd_status':resume.TDD,'published':False,'commit_after':None,
            'attempts':[{'exit':0,'export_sha256':resume.sha(raw)}],'tdd_frozen_tests':frozen}
    assert resume.save(old,report,bind,True)
    return SimpleNamespace(oid=oid,old=old,baseline=baseline,raw=raw,bind=bind,issue=issue,frozen=frozen)


def start_resume(tmp_path, monkeypatch, case, *, gate='pass', binding=None, omit_criteria=False, **changes):
    key=tmp_path/'provider.key'
    durable(key,b'fixture-key')
    monkeypatch.setattr(flow,'load_config',lambda *a:{'provider':'opencode','base_url':'https://opencode.ai/zen/v1','proxy_image':'fixture'})
    monkeypatch.setattr(flow,'produce',lambda *a,**k:pytest.fail('development or correction must never run'))
    monkeypatch.setattr(svc.Services,'preplan',lambda *a:pytest.fail('planner must never run'))
    calls=[]
    def audit(self,repo,raw,current,generate):
        assert raw==case.raw and current['tdd_status']==resume.TDD
        assert self.options['acceptance_strict'] and self.remaining_review==self.remaining_acceptance==0
        assert not self.options['commit_message']
        calls.append('audits')
        self.rows.extend([{'kind':'review','status':'COMPLETED','verdict':'PASS'},
                          {'kind':'security','status':'COMPLETED','verdict':'PASS'},
                          {'kind':'shield','status':'COMPLETED','verdict':'PASS'}])
        if gate!='pass':
            self.rows.append({'kind':'acceptance_controller','status':'FAIL'})
            return {'blocked':'acceptance-scope-decision-required','reports':self.rows}
        return {'reports':self.rows}
    monkeypatch.setattr(svc.Services,'after_tests',audit)
    phases=[]
    options={'tdd':True,'tdd_refactor':True,'review':True,'security':True,'shield':True,'review_gate':True,'acceptance':True}
    options.update(changes)
    result=flow.run(case.source,case.oid,tmp_path/'new-run','same feature',('app.py',),tmp_path/'lock',tmp_path/'seccomp',tmp_path/'scanner','a'*64,
        key_file=key,model='opencode/big-pickle',egress='fixture',authorized=True,runtime_unqualified=True,
        provider_config=tmp_path/'provider.json',phase_options=options,ecc_source=tmp_path/'ecc.zip',
        issue=case.issue|{'criteria':[] if omit_criteria else criteria(case.issue['description'])},checkpoint_binding=binding or case.bind,resume_candidate=case.old,progress=phases.append)
    return result,calls,phases


def test_recover_without_development_with_real_git_and_red_green(blocked,tmp_path,monkeypatch):
    result,calls,phases=start_resume(tmp_path,monkeypatch,blocked)
    assert result['status']=='PASS',result
    assert result['resumed_candidate'] and result['development_called'] is False
    assert result['tdd_status']==resume.TDD and result['tdd_frozen_tests']==blocked.frozen
    assert [r['exit'] for r in result['test_reports']]==[0,1,0,0]
    assert 'TDD_RED' in phases and 'DEVELOPMENT' not in phases and 'DESIGN_PLAN' not in phases
    assert calls==['audits'] and result['review_bundle']=='review.bundle'
    repo=tmp_path/'new-run'/'candidate'
    assert real.git(repo,'rev-parse','HEAD^').decode().strip()==blocked.oid
    assert (repo/'app.py').read_bytes()==b'value = 2\n'
    assert (blocked.source/'app.py').read_bytes()==b'value = 1\n'
    assert not result['published'] and not result['production_ready']


def test_resume_fails_closed_and_can_checkpoint_again(blocked,tmp_path,monkeypatch):
    result,calls,phases=start_resume(tmp_path,monkeypatch,blocked,gate='fail')
    assert result['status']=='BLOCKED' and result['acceptance_checkpoint_saved'] is True
    assert calls==['audits'] and result['commit_after'] is None
    assert 'COMMIT' not in phases
    assert (tmp_path/'new-run'/resume.CANDIDATE).read_bytes()==blocked.raw


@pytest.mark.parametrize('gate',['review','security','shield','review_gate','acceptance','tdd'])
def test_resume_cannot_disable_gate(checkpoint,tmp_path,monkeypatch,gate):
    checkpoint.source=tmp_path/'source'
    checkpoint.source.mkdir()
    monkeypatch.setattr(flow,'load_runtime_manifest',lambda *a:{'images':{}})
    monkeypatch.setattr(flow,'Docker',lambda:SimpleNamespace())
    with pytest.raises(ValueError,match='acceptance-resume-gates-required-' + gate.replace('_', '-') + '$'):
        start_resume(tmp_path,monkeypatch,checkpoint,**{gate:False})


@pytest.mark.parametrize('options,reason', [({'omit_criteria':True},'criteria'), ({'design':True},'design')])
def test_resume_missing_criteria_or_design_requirement_refused(checkpoint,tmp_path,monkeypatch,options,reason):
    checkpoint.source=tmp_path/'source'
    checkpoint.source.mkdir()
    monkeypatch.setattr(flow,'load_runtime_manifest',lambda *a:{'images':{}})
    monkeypatch.setattr(flow,'Docker',lambda:SimpleNamespace())
    with pytest.raises(ValueError,match='acceptance-resume-gates-required-' + reason + '$'):
        start_resume(tmp_path,monkeypatch,checkpoint,**options)


@pytest.mark.parametrize('field,value',[('base_commit','f'*40),('project','other/code'),('task_sha256','f'*64),('iid',8),('profile','node'),('allowed',['unrelated.py'])])
def test_checkpoint_identity_refuses_changed_task_or_base(checkpoint,field,value):
    with pytest.raises(ValueError,match='acceptance-checkpoint-binding'):
        resume.load(checkpoint.old,checkpoint.bind|{field:value},checkpoint.baseline,True)


def test_label_change_does_not_change_task_binding(checkpoint):
    updated=resume.identity('https://gitlab.example','team/code','main',checkpoint.issue|{'updated_at':'later'},checkpoint.oid,'python-unittest',('app.py',),())
    assert updated==checkpoint.bind
    assert resume.load(checkpoint.old,updated,checkpoint.baseline,True)[0]==checkpoint.raw


@pytest.mark.parametrize('case',['candidate','frozen','baseline','perms','symlink','downgrade'])
def test_checkpoint_corruption_refused(checkpoint,case):
    path=checkpoint.old/resume.META
    meta=json.loads(path.read_text())
    baseline=checkpoint.baseline
    if case=='candidate':
        (checkpoint.old/resume.CANDIDATE).write_bytes(b'bad')
    elif case=='frozen':
        meta['frozen']['tests/test_feature.py']='0'*64
        path.write_bytes(resume.canonical(meta))
    elif case=='baseline':
        baseline=b'changed'
    elif case=='perms':
        path.chmod(0o644)
    elif case=='symlink':
        path.rename(checkpoint.old/'meta-real')
        path.symlink_to(checkpoint.old/'meta-real')
    else:
        meta['runtime_unqualified']=False
        path.write_bytes(resume.canonical(meta))
    with pytest.raises((OSError,ValueError)):
        resume.load(checkpoint.old,checkpoint.bind,baseline,True)


def test_only_acceptance_block_can_checkpoint():
    report={'status':'BLOCKED','reason':'ecc-review-correction-unavailable','test_exit':0,'tdd_status':resume.TDD,'published':False,'commit_after':None}
    assert not resume.eligible(report)
    assert resume.eligible(report|{'review_reports':[{'kind':'acceptance_controller','status':'FAIL'}]})
    for change in ({'test_exit':1},{'tdd_status':'RED_GREEN_OBSERVED'},{'published':True},{'commit_after':'x'},{'reason':'agentshield-findings-or-unavailable'}):
        assert not resume.eligible(report|change)


@pytest.mark.skipif(shutil.which('gpg') is None,reason='GPG unavailable')
def test_real_encrypted_artifact_roundtrip_authentication(checkpoint,tmp_path,monkeypatch):
    secret='73'*32
    path=tmp_path/'artifact.gpg'
    digest=transport.encrypt(checkpoint.old,path,secret)
    ciphertext=path.read_bytes()
    assert hashlib.sha256(ciphertext).hexdigest()==digest
    assert checkpoint.raw not in ciphertext and b'value = 2' not in ciphertext and secret.encode() not in ciphertext
    imported=tmp_path/'imported'
    transport.decrypt(path,imported,secret)
    assert resume.load(imported,checkpoint.bind,checkpoint.baseline,True)[0]==checkpoint.raw
    def not_decrypt(*a,**kw):
        pytest.fail('authentication must precede decryption')
    monkeypatch.setattr(transport,'gpg',not_decrypt)
    with pytest.raises(ValueError,match='authentication'):
        transport.decrypt(path,tmp_path/'badkey','18'*32)
    path.write_bytes(ciphertext[:-1]+bytes([ciphertext[-1]^1]))
    with pytest.raises(ValueError,match='authentication'):
        transport.decrypt(path,tmp_path/'tampered',secret)
    assert not (tmp_path/'badkey').exists() and not (tmp_path/'tampered').exists()


@pytest.mark.parametrize('secret',['','short','z'*64,'a'*63])
def test_checkpoint_key_requires_256_bit_hex(secret):
    with pytest.raises(ValueError,match='checkpoint-key-required'):
        transport.keys(secret)


@pytest.mark.parametrize('updates', [{'DRY_RUN_INPUT':'true'},{'SONDE_INPUT':'true'}, {'ISSUE_INPUT':''},{'BATCH_INPUT':'true'},{'QUALIFY_ONLY_INPUT':'true'},{'V2_AUTO_PREPARE':'false'}])
def test_checkpoint_dispatch_requires_explicit_live_issue(tmp_path,monkeypatch,updates):
    from scripts import v2_actions as actions
    from tests.test_v2_actions import BASE, FakeAPI
    monkeypatch.setattr(actions,'GitLab',FakeAPI)
    monkeypatch.setattr(actions,'clone_pinned',lambda *a,**k:pytest.fail('must refuse before clone'))
    env=BASE|{'DRY_RUN_INPUT':'false','V2_AUTO_PREPARE':'true','CHECKPOINT_INPUT':'true','V2_CHECKPOINT_KEY':'ab'*32}|updates
    with pytest.raises(ValueError,match='acceptance-checkpoint-explicit-live-issue-required'):
        actions.run(env,tmp_path,{},'fixture-token','fixture-key')


def test_checkpoint_key_never_inherited(tmp_path,monkeypatch,capsys):
    from scripts import v2_actions as actions
    secret='cd'*32
    for k,v in {'V2_CHECKPOINT_KEY':secret,'RUNNER_TEMP':str(tmp_path),'OPENCODE_RUNTIME':'v2','GITLAB_TOKEN':'test-token'}.items():
        monkeypatch.setenv(k,v)
    monkeypatch.delenv('GITHUB_SHA',raising=False)
    def dispatch(env,temp,report,token,key):
        assert env['V2_CHECKPOINT_KEY']==secret
        assert 'V2_CHECKPOINT_KEY' not in os.environ and 'V2_CHECKPOINT_KEY' not in actions.clean_env()
        report['status']='PASS'
    monkeypatch.setattr(actions,'dispatch',dispatch)
    old=os.umask(0o077)
    try:
        assert actions.main()==0
    finally:
        os.umask(old)
    assert secret not in capsys.readouterr().out
    assert secret not in (tmp_path/'pipeline-v2-summary.json').read_text()


def test_checkpoint_secret_detected_before_encryption(checkpoint,tmp_path,monkeypatch):
    secret='de'*32
    (checkpoint.old/resume.CANDIDATE).write_bytes(secret.encode())
    monkeypatch.setattr(transport,'gpg',lambda *a,**k:pytest.fail('do not encrypt a leaked key'))
    with pytest.raises(ValueError,match='acceptance-checkpoint-secret-in-data'):
        transport.encrypt(checkpoint.old,tmp_path/'invalid.gpg',secret)
