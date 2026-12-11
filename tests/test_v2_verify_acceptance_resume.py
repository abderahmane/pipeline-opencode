"""Synthetic summaries verify the verifier; never claim LIVE evidence."""
import pytest

from opencode_pipeline.v2_acceptance_resume import TDD
from scripts.v2_verify_acceptance_resume import check

TREE='a'*40

def pair():
    shared={'engine_tree':TREE,'engine_commit':'b'*40,'mode':'live','provider_transport':'native-opencode',
            'production_ready':False,'tdd_status':TDD,'test_exit':0,'base_commit':'c'*40,'commit_before':'c'*40,
            'tdd_frozen_sha256':'d'*64,'tdd_frozen_count':1,'issue':157,'issue_project':'team/tasks','project':'team/app',
            'target':'main','test_profile':'node','acceptance_candidate_sha256':'e'*64}
    blocked=shared|{'status':'BLOCKED','reason':'acceptance-scope-decision-required','published':False,
                    'acceptance_checkpoint_saved':True,'acceptance_checkpoint_sha256':'f'*64}
    resumed=shared|{'status':'PASS','published':True,'issue_feedback':'PASS','commit_after':'1'*40,
                    'resumed_candidate':True,'development_called':False,'prior_suite_required':True,'prior_suite_exits':[0],
                    'phases':['ACCEPTANCE_RESUME','TDD_BASELINE','TDD_RED','TESTS','ECC_REVIEW','ECC_SECURITY','AGENTSHIELD','ACCEPTANCE','COMMIT','DRAFT_PUBLICATION','DRAFT_PASS'],
                    'final_gates':{k:'PASS' for k in ('review','security','shield','acceptance_controller')},
                    'operation_reports':[{'kind':k,'status':s} for k,s in [('tdd_baseline','PASS'),('tdd_red','FAIL'),('tests','PASS'),('prior_tests','PASS'),('acceptance_controller','PASS')]],
                    'native_audits':{'controller_overlap_observed':True,'sessions':[{'kind':'review','model':'opencode/big-pickle','successful':1,'slot':61,'started_ns':1,'ended_ns':4},
                        {'kind':'security','model':'openrouter/free-model','successful':1,'slot':62,'started_ns':2,'ended_ns':5}]}}
    return blocked,resumed

def test_report_pair_consistent_without_promotion():
    a,b=pair()
    result=check(a,b,TREE,multifournisseur=True)
    assert result['status']=='PASS_REPORT_CONSISTENCY' and result['multifournisseur_observed']
    assert result['production_ready'] is False and result['full_native_live_qualified'] is False

@pytest.mark.parametrize('key,value',[('engine_tree','3'*40),('acceptance_candidate_sha256','5'*64),('tdd_frozen_count',2),('development_called',True),('published',False),('prior_suite_exits',[1]),('final_gates',{'review':'PASS'}),('operation_reports',[]),('native_generations',[{'stage':'development'}]),('native_audits',{})])
def test_reject_missing_or_changed_evidence(key,value):
    a,b=pair()
    b[key]=value
    assert check(a,b,TREE)['status']=='BLOCKED'

def test_no_multifournisseur_claim_with_one_provider():
    a,b=pair()
    b['native_audits']['sessions'][1]['model']='opencode/other'
    assert check(a,b,TREE)['status']=='PASS_REPORT_CONSISTENCY'
    assert check(a,b,TREE,multifournisseur=True)['status']=='BLOCKED'

def test_reject_phase_overlap_claim_without_intersecting_sessions():
    a,b=pair()
    b['native_audits']['sessions'][1].update(started_ns=6,ended_ns=9)
    assert check(a,b,TREE)['status']=='BLOCKED'
