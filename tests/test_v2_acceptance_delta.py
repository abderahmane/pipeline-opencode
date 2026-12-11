"""LIVE #157 regressions using real archives and isolated, mocked ECC verdicts."""
import hashlib
import json
import re

import pytest

from opencode_pipeline import acceptance
from opencode_pipeline import v2_phase_services as svc
from opencode_pipeline import v2_review_policy as policy
from opencode_pipeline.v2_ecc_hooks import observe_native
from opencode_pipeline.v2_live_evidence import generation_evidence
from tests.test_v2_live_anomalies import service
from tests.test_v2_review_policy import archive

GENERIC = "Respect des instructions d'AGENTS.md."
SUMMARY = 'Résumé des résultats en français.'


def verdict(criteria, status='met', proof='src/app.js:4'):
    return 'VERDICT_CRITERES: '+json.dumps({'criteres':[{'id':c,'statut':status,'preuve':proof} for c in criteria]},ensure_ascii=False)


def setup_service(tmp_path, monkeypatch, *, baseline_status='unmet', candidate_status='met', baseline_output=None):
    s=service(tmp_path,security=True,shield=True,review_gate=True,acceptance=True,acceptance_fixes=1,seconds=10)
    s.criteria=[acceptance.Criterion(157,1,'HTTP 204'),acceptance.Criterion(157,8,GENERIC),acceptance.Criterion(157,12,SUMMARY)]
    s.task='Ajouter DELETE uniquement, sans nouvelle dépendance.'
    base=archive({'AGENTS.md':'Use CORS.\n','src/app.js':'existing routes\n','package.json':'{}\n'})
    green=archive({'AGENTS.md':'Use CORS.\n','src/app.js':'existing routes\nnew DELETE route\n','package.json':'{}\n','test/delete.test.js':'test\n'})
    (tmp_path/'baseline.tar').write_bytes(base)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff --git a/src/app.js b/src/app.js\n+new DELETE route\n')
    monkeypatch.setattr(svc,'scan_output',lambda *a,**k:None)
    monkeypatch.setattr(svc,'shield_one',lambda *a,**k:{'kind':'shield','status':'COMPLETED','verdict':'PASS','critical':0,'high':0})
    monkeypatch.setattr(s,'call_row',lambda raw,kind,*a,**kw:{'kind':kind,'status':'COMPLETED','text':'VERDICT: PASS'})
    calls=[]
    def call(raw,kind,prompt,**kwargs):
        calls.append((kind,raw,prompt))
        if kind=='acceptance_baseline':
            assert raw==base
            assert '[157.8]' in prompt and '[157.12]' not in prompt
            assert 'Aucune affirmation sur le candidat futur ni sur les tests' in prompt
            text=baseline_output if baseline_output is not None else verdict(['157.8'],baseline_status,'AGENTS.md:1; CORS absent du code initial')
        else:
            assert raw==green
            assert '[157.8]' in prompt and 'Constats ECC sur la référence originale' in prompt
            assert hashlib.sha256(base).hexdigest() in prompt
            assert 'N’ignore' in prompt or "N'ignore" in prompt
            assert '157.12' not in prompt
            text=verdict(['157.1','157.8'],candidate_status,'Diff: route seule; absence CORS préexistante')
        s.rows.append({'kind':kind,'status':'COMPLETED','text':text})
        return text
    monkeypatch.setattr(s,'call',call)
    report={'tdd_status':'RED_GREEN_REFACTOR_OBSERVED','test_exit':0,'test_reports':[{'kind':'tests','exit':0}]}
    return s,green,calls,report


def test_live_157_baseline_debt_and_french_summary_do_not_request_cors(tmp_path,monkeypatch):
    s,green,calls,report=setup_service(tmp_path,monkeypatch)
    result=s.after_tests(tmp_path,green,report,lambda *a:pytest.fail('baseline debt cannot request code changes'))
    assert not result.get('blocked') and not result.get('candidate')
    assert [c[0] for c in calls]==['acceptance_baseline','acceptance']
    gate=next(row for row in result['reports'] if row['kind']=='acceptance_controller')
    assert gate['status']=='PASS'
    judgments={j['id']:j for j in json.loads(gate['text'])}
    assert judgments['157.8']['source']=='ecc' and judgments['157.8']['status']=='met'
    assert judgments['157.12']['source']=='controller' and judgments['157.12']['status']=='met'
    summary=next(row for row in result['reports'] if row['kind']=='summary_fr')['text']
    assert 'RED, GREEN et REFACTOR observés' in summary and 'Tests : dernière suite complète réussie' in summary
    assert 'AgentShield : PASS' in summary and 'non présumée' in summary


@pytest.mark.parametrize('baseline_status',['met','unmet'])
def test_baseline_does_not_waive_candidate_noncompliance(tmp_path,monkeypatch,baseline_status):
    s,green,calls,report=setup_service(tmp_path,monkeypatch,baseline_status=baseline_status,candidate_status='unmet')
    result=s.after_tests(tmp_path,green,report,lambda *a:pytest.fail('general compliance must not authorize widening scope'))
    assert result['blocked']=='acceptance-scope-decision-required'
    assert not result.get('candidate')


@pytest.mark.parametrize('output',['truncated',verdict(['157.8'],'unverifiable','cannot see baseline'),verdict(['157.8'],'met',''),verdict(['157.8'],'unmet','')])
def test_missing_baseline_evidence_fails_closed(tmp_path,monkeypatch,output):
    s,green,calls,report=setup_service(tmp_path,monkeypatch,baseline_output=output)
    assert s.after_tests(tmp_path,green,report,None)['blocked']=='acceptance-baseline-incomplete'
    assert [c[0] for c in calls]==(['acceptance_baseline']*2 if output=='truncated' else ['acceptance_baseline'])


def test_baseline_binding_and_reuse(tmp_path,monkeypatch):
    s,green,calls,report=setup_service(tmp_path,monkeypatch)
    assert not s.after_tests(tmp_path,green,report,None).get('blocked')
    assert not s.after_tests(tmp_path,green,report,None).get('blocked')
    assert [c[0] for c in calls].count('acceptance_baseline')==1
    (tmp_path/'baseline.tar').write_bytes(b'changed')
    assert s.after_tests(tmp_path,green,report,None)['blocked']=='acceptance-baseline-changed'


def test_explicit_rule_and_readme_are_not_reinterpreted():
    for text in ("Respect des instructions d’AGENTS.md et ajout de CORS", 'Corriger CORS exigé par AGENTS.md',
                 'Respect des instructions d\'AGENTS.md sans aucune exception'):
        c=acceptance.Criterion(157,1,text)
        assert not policy.agents_delta_criterion(c)
        assert policy.controller_criterion(c,{},[]) is None
    assert policy.agents_delta_criterion(acceptance.Criterion(157,1,'Respect des instructions d’AGENTS.md.'))
    assert policy.controller_criterion(acceptance.Criterion(157,2,'Résumé des résultats en français dans README.md'),{},[]) is None


def test_summary_claim_requires_real_matching_report():
    c=acceptance.Criterion(157,12,SUMMARY)
    report={'tdd_status':'RED_GREEN_REFACTOR_OBSERVED','test_exit':0,'test_reports':[{'kind':'tests','exit':0}]}
    assert policy.controller_criterion(c,report,[]).status==acceptance.UNMET
    fake={'kind':'summary_fr','status':'COMPLETED','text':'Résumé des résultats en français\nTous les tests et audits réussis'}
    assert policy.controller_criterion(c,report,[fake]).status==acceptance.UNMET
    summary=policy.build_summary_fr(report,[])
    assert 'AgentShield : non validé' in summary
    assert policy.controller_criterion(c,report,[fake|{'text':summary}]).status==acceptance.MET
    assert policy.controller_criterion(c,report|{'test_exit':1},[fake|{'text':summary}]).status==acceptance.UNMET


def test_preplan_is_given_scope_and_all_criteria(tmp_path,monkeypatch):
    s=service(tmp_path)
    s.criteria=[acceptance.Criterion(157,1,'No additional dependencies'),acceptance.Criterion(157,2,GENERIC)]
    def call(raw,kind,prompt,**kw):
        assert 'baseline debt separately' in prompt and 'No additional dependencies' in prompt and GENERIC in prompt
        return 'DECISION_REQUIRED: incompatible explicit requirements'
    monkeypatch.setattr(s,'call',call)
    s.preplan(b'baseline','task')
    assert s.decision_required


def encode_events(rows):
    return '\n'.join(json.dumps(r) for r in rows).encode()


@pytest.mark.parametrize('events,unchanged,expected',[
    ([{'event':'setup'}],True,'NOT_APPLICABLE_NO_CHANGES'),
    ([{'event':'setup'}],False,'OBSERVED_INCOMPLETE'),
    ([{'event':'setup'},{'event':'before','tool':'edit','id':'a'*64}],True,'OBSERVED_INCOMPLETE'),
    ([{'event':'setup'},{'event':'before','tool':'edit','id':'a'*64},{'event':'failed','tool':'edit','id':'a'*64}],True,'OBSERVED_INCOMPLETE'),
])
def test_hook_noop_requires_verified_no_edit_events(tmp_path,events,unchanged,expected):
    folder=tmp_path/('a'*24)
    folder.mkdir()
    candidate=folder/'candidate.tar'
    candidate.write_bytes(b'archive')
    observation=observe_native(encode_events(events))
    proof={'export_sha256':hashlib.sha256(b'archive').hexdigest(),'provider_transport':'native-opencode',
        'session':{'http':{'requests':3,'successful':3}},'ecc_native_hooks':observation}
    (folder/'evidence.json').write_text(json.dumps(proof))
    assert generation_evidence(candidate,tmp_path,'tdd-refactor',3,'opencode/big-pickle',True,no_change=unchanged)['hooks']==expected


def test_old_or_missing_hook_proof_not_treated_as_noop(tmp_path):
    folder=tmp_path/('a'*24)
    folder.mkdir()
    candidate=folder/'candidate.tar'
    candidate.write_bytes(b'archive')
    proof={'export_sha256':hashlib.sha256(b'archive').hexdigest(),'provider_transport':'native-opencode',
           'ecc_native_hooks':{'status':'OBSERVED_INCOMPLETE','calls':{}}}
    (folder/'evidence.json').write_text(json.dumps(proof))
    assert generation_evidence(candidate,tmp_path,'tdd-refactor',3,'opencode/big-pickle',True,no_change=True)['hooks']=='OBSERVED_INCOMPLETE'


def test_french_summary_is_delivered_through_existing_report_sink(tmp_path,monkeypatch,capsys):
    from opencode_pipeline import v2_test_sandbox
    from scripts import v2_actions as actions
    monkeypatch.setattr(v2_test_sandbox,'scan_output',lambda *a,**k:None)
    summary=policy.build_summary_fr({},[])
    rows,notes=actions.operation_reports({'review_reports':[{'kind':'summary_fr','status':'COMPLETED','text':summary}]},tmp_path,tmp_path/'scanner',())
    assert rows==[{'kind':'summary_fr','status':'COMPLETED'}] and summary.splitlines()[0] in notes[0]
    assert summary.splitlines()[0] in capsys.readouterr().out


@pytest.mark.parametrize('wording', [
    'Cycle TDD RED → GREEN → REFACTOR réellement observé.',
    'Cycle TDD RED -> GREEN -> REFACTOR observé.',
    'Cycle TDD RED → GREEN → REFACTOR démontré.',
])
@pytest.mark.parametrize('status', ['RED_GREEN_REFACTOR_OBSERVED', 'RED_OBSERVED', 'CHARACTERIZATION_GREEN', None])
def test_live_158_tdd_process_criterion_requires_host_evidence(wording, status):
    c=acceptance.Criterion(158,9,wording)
    report={'tdd_status':status,'resumed_candidate':True}
    result=policy.controller_criterion(c,report,[])
    assert result is not None
    assert result.status == (acceptance.MET if status=='RED_GREEN_REFACTOR_OBSERVED' else acceptance.UNMET)


@pytest.mark.parametrize('wording', [
    'Cycle TDD RED → GREEN → REFACTOR réellement observé et couverture à 100%.',
    'Cycle TDD RED → GREEN → REFACTOR réellement observé dans README.md.',
    'Cycle TDD RED → GREEN → REFACTOR non observé.',
])
def test_tdd_process_matching_does_not_swallow_extra_requirements(wording):
    c=acceptance.Criterion(158,9,wording)
    assert policy.controller_criterion(c,{'tdd_status':'RED_GREEN_REFACTOR_OBSERVED'},[]) is None


@pytest.mark.parametrize('tdd,scope_answer,expected', [
    ('RED_GREEN_REFACTOR_OBSERVED','SCOPE_VERDICT: PASS\nSCOPE_EVIDENCE: src/app.js: original operations unchanged, new lookup only.',None),
    ('RED_GREEN_REFACTOR_OBSERVED','VERDICT: PASS','semantic-scope-inconclusive'),
    ('RED_GREEN_REFACTOR_OBSERVED','SCOPE_VERDICT: FAIL\nSCOPE_EVIDENCE: src/app.js: PATCH contract changed.','semantic-scope-out-of-scope'),
    ('RED_OBSERVED','SCOPE_VERDICT: PASS\nSCOPE_EVIDENCE: src/app.js: original operations unchanged.','acceptance-process-not-proven'),
])
def test_live_158_resume_tdd_criterion_and_scope_gate(tmp_path,monkeypatch,tdd,scope_answer,expected):
    s=service(tmp_path,security=True,shield=True,review_gate=True,review_fixes=0,
              acceptance=True,acceptance_strict=True,acceptance_fixes=0,scope_review=True,seconds=10)
    s.criteria=[acceptance.Criterion(158,i+1,text) for i,text in enumerate([
        'Retourner HTTP 200 avec l’objet complet de la tâche existante.',
        'Retourner HTTP 404 avec le message « Tâche non trouvée » lorsque l’identifiant est inexistant.',
        'Retourner HTTP 400 avec le message « ID invalide » pour un identifiant invalide.',
        'La consultation ne modifie aucune tâche.',
        'Les comportements des routes existantes restent strictement inchangés.',
        'Aucun test existant n’est modifié, supprimé ou désactivé.',
        'Aucune nouvelle dépendance n’est introduite.',
        'Respect des instructions AGENTS.md sans introduire de nouvel écart.',
        'Cycle TDD RED → GREEN → REFACTOR réellement observé.',
        'Tous les tests passent.', 'Revues ECC et AgentShield exécutées.', SUMMARY])]
    s.task='Ajouter GET uniquement.'
    base=archive({'src/app.js':'existing routes\n'})
    raw=archive({'src/app.js':'existing routes\nnew GET route\n','test/get-todo.test.js':'frozen test\n'})
    (tmp_path/'baseline.tar').write_bytes(base)
    monkeypatch.setattr(svc,'git',lambda *a,**k:b'diff')
    monkeypatch.setattr(svc,'scan_output',lambda *a,**k:None)
    monkeypatch.setattr(svc,'shield_one',lambda *a,**k:{'kind':'shield','status':'COMPLETED','verdict':'PASS'})
    scope_calls=[]
    def call_row(raw,kind,prompt,**kw):
        if kind=='scope_segment':
            from tests.test_v2_semantic_scope import response
            scope_calls.append(raw)
            text=(response(prompt,'FAIL' if 'SCOPE_VERDICT: FAIL' in scope_answer else 'PASS') if 'SCOPE_VERDICT:' in scope_answer else scope_answer)
            return {'kind':kind,'status':'COMPLETED','text':text,'model':'opencode/big-pickle','requests':2,'successful':2}
        return {'kind':kind,'status':'COMPLETED','text':'VERDICT: PASS'}
    monkeypatch.setattr(s,'call_row',call_row)
    batches=[]
    def call(raw,kind,prompt,**kw):
        assert kind=='acceptance'
        ids=re.findall(r'^\[(158\.\d+)\]',prompt,re.M)
        batches.extend(ids)
        return verdict(ids)
    monkeypatch.setattr(s,'call',call)
    report={'tdd_status':tdd,'test_exit':0,'test_reports':[{'kind':'tests','exit':0}],
            'resumed_candidate':True,'file_inventory':{'modified':['src/app.js']}}
    result=s.after_tests(tmp_path,raw,report,lambda *a:pytest.fail('resume must not regenerate'))
    assert result.get('blocked')==expected
    assert batches==[f'158.{i}' for i in range(1,9)]
    gate=next(r for r in result['reports'] if r['kind']=='acceptance_controller')
    results={r['id']:r for r in json.loads(gate['text'])}
    assert len(results)==12 and results['158.9']['source']=='controller'
    assert results['158.9']['status']==('unmet' if tdd=='RED_OBSERVED' else 'met')
    if tdd=='RED_OBSERVED':
        assert gate['status']=='FAIL' and not scope_calls
    else:
        assert gate['status']=='PASS' and scope_calls==([raw,raw] if scope_answer=='VERDICT: PASS' else [raw])
        assert report['semantic_scope']['candidate_sha256']==hashlib.sha256(raw).hexdigest()
