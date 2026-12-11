"""Synthetic evidence checks; not a real qualification."""
import pytest

from scripts.v2_verify_live_scope import check
from tests.test_v2_verify_acceptance_resume import TREE, pair


def summary():
    _, row=pair()
    digest='e'*64
    row.update(scope_review_required=True,tested_candidate_sha256=digest,
        semantic_scope={'status':'PASS','baseline_sha256':'a'*64,'candidate_sha256':digest,'scope_evidence_sha256':'b'*64,'model':'opencode/big-pickle','requests':3,'successful':3},
        file_inventory_status='VERIFIED_TESTED_CANDIDATE',actual_new_files=['tests/test_feature.py'],
        actual_file_inventory={'added':['tests/test_feature.py'],'modified':['app.py'],'removed':[],'added_tests':['tests/test_feature.py']})
    row['final_gates']['scope_review']='PASS'
    row['phases'].insert(row['phases'].index('COMMIT'),'SEMANTIC_SCOPE')
    for session in row['native_audits']['sessions']:
        session.update(candidate_sha256=digest,verdict='PASS',blocking=False)
    return row


def test_successful_final_pair_distinct_providers():
    result=check(summary(),TREE,multifournisseur=True)
    assert result['status']=='PASS_REPORT_CONSISTENCY' and result['multifournisseur_observed']
    assert result['production_ready'] is False and result['full_native_live_qualified'] is False


@pytest.mark.parametrize('mutation',[
    lambda r:r['semantic_scope'].update(candidate_sha256='a'*64),
    lambda r:r['actual_file_inventory'].update(added=['unreported.py']),
    lambda r:r['final_gates'].update(scope_review='NOT_PASS'),
    lambda r:r['native_audits']['sessions'][1].update(model='opencode/other'),
    lambda r:r['native_audits']['sessions'][1].update(candidate_sha256='a'*64),
    lambda r:r['native_audits']['sessions'][1].update(verdict='FAIL'),
    lambda r:r['native_audits']['sessions'][1].update(started_ns=6,ended_ns=9),
    lambda r:r['phases'].remove('SEMANTIC_SCOPE'),
    lambda r:r.update(published=False),
])
def test_reject_false_qualification(mutation):
    row=summary()
    mutation(row)
    assert check(row,TREE,multifournisseur=True)['status']=='BLOCKED'


def test_resume_requires_new_scope_gate_and_exact_digest():
    from scripts.v2_verify_acceptance_resume import check as resume_check
    blocked,_=pair()
    resumed=summary()
    blocked['scope_review_required']=True
    assert resume_check(blocked,resumed,TREE,multifournisseur=True)['status']=='PASS_REPORT_CONSISTENCY'
    resumed['tested_candidate_sha256']='9'*64
    assert resume_check(blocked,resumed,TREE,multifournisseur=True)['status']=='BLOCKED'


@pytest.mark.parametrize('mutation',['valid','missing','bad_digest','missing_synthesis','duplicates','stale_contract'])
def test_segmented_summary_proof_required(mutation):
    from opencode_pipeline.v2_semantic_scope import SCOPE_SCHEMA, digest, encoded
    row=summary()
    scope=row['semantic_scope']
    binding={'schema':SCOPE_SCHEMA,'baseline_sha256':scope['baseline_sha256'],'candidate_sha256':scope['candidate_sha256'],
             'objective_sha256':'c'*64,'contract_sha256':'d'*64,'policy':'ADDITIVE_ONLY','segment_sha256':['1'*64,'2'*64]}
    if mutation!='missing':
        scope.update(binding,scope_evidence_sha256=digest(encoded(binding)),synthesis_sha256='3'*64)
    if mutation=='bad_digest':
        scope['scope_evidence_sha256']='f'*64
    if mutation=='missing_synthesis':
        scope['synthesis_sha256']=None
    if mutation=='duplicates':
        scope['segment_sha256']=['1'*64,'1'*64]
    if mutation=='stale_contract':
        scope['contract_sha256']='f'*64
    assert (check(row,TREE,require_segmented=True)['status']=='PASS_REPORT_CONSISTENCY')==(mutation=='valid')
