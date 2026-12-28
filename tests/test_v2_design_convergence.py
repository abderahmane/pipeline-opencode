"""V2 design regression: verified orchestration, no provider or Docker needed."""
import json
from pathlib import Path

import pytest

from opencode_pipeline import v2_design_review as design
from opencode_pipeline.v2_phase_services import Services
from scripts.v2_actions import review_options

MODEL = 'opencode/big-pickle'
PLAN = 'Implement the endpoint, add tests only before RED, and preserve existing routes.'
FIXED = PLAN + '\nUse a scoped fixed clock with unique IDs, restore it after each test.'
FINDING = {'gravite': 'eleve', 'texte': 'Tests: use a deterministic clock to avoid duplicate IDs.'}
ADVISORY = {'gravite': 'moyen', 'texte': 'Check the all-completed case explicitly.'}


def plan(text=PLAN):
    return 'PLAN_DEBUT\n'+text+'\nPLAN_FIN\nPLAN_READY'


def verdict(status='pass', findings=(), resolutions=None):
    row = {'statut': status, 'findings': list(findings)}
    if resolutions is not None:
        row['resolutions'] = resolutions
    return 'VERDICT_CONCEPTION: '+json.dumps(row)


def resolution(fid='F1', state='resolved', proof='Use a scoped fixed clock with unique IDs'):
    return {'id': fid, 'statut': state, 'preuve': proof}


def options(mode='fast', cycles=1, **overrides):
    return review_options({'DESIGN_REVIEW_ENABLED':'true','DESIGN_REVIEW_MODE':mode,
                           'DESIGN_REVIEW_MAX_CYCLES':str(cycles), **overrides}, MODEL)


def service(tmp_path, opt):
    phases = []
    s = Services(tmp_path, {}, Path('seccomp'), Path('scanner'), 'a'*64, {}, 'net',
                 'key', Path('ecc'), opt, phases.append,
                 {'iid':159,'project':'example/app','criteria':[
                     'Revues ECC et AgentShield exécutées',
                     'Résumé des résultats en français',
                     'Cycle TDD RED → GREEN → REFACTOR réellement observé',
                     'La consultation ne modifie aucune tâche',
                 ]}, MODEL)
    return s, phases


def simulate(monkeypatch, s, responses):
    calls = []
    iterator = iter(responses)
    def call_row(raw, kind, prompt, **kwargs):
        calls.append((kind,prompt,kwargs))
        response = next(iterator)
        return {'kind':kind,'status':'COMPLETED','text':response} if response is not None else {'kind':kind,'status':'UNAVAILABLE'}
    monkeypatch.setattr(s, 'call_row', call_row)
    return calls


def test_fast_pass_preserves_controller_gates_and_advice(monkeypatch,tmp_path):
    s, phases = service(tmp_path, options())
    calls = simulate(monkeypatch,s,[plan(),verdict(findings=[ADVISORY]),verdict()])
    context = s.preplan(b'baseline','new aggregate endpoint')
    assert context and not s.decision_required
    assert [c[2]['command'] for c in calls] == ['plan','code-review','security']
    assert phases == ['DESIGN_PLAN','DESIGN_REVIEW','DESIGN_REVIEW_FUNCTIONAL','DESIGN_REVIEW_SECURITY']
    for _,prompt,_ in calls:
        assert 'AUCUNE réussite présumée' in prompt
        assert 'AgentShield : activé' in prompt
        assert 'summary_fr' in prompt
        assert 'tdd_status' in prompt
        assert 'Critères reconnus comme processus' in prompt
    assert 'UN SEUL plan COMPLET' in calls[0][1]
    assert 'AUSSI toutes les exigences' in calls[1][1]
    assert ADVISORY['texte'] in context
    assert s.rows[-1]['verdict']=='PASS'
    assert s.rows[-1]['blocking_open']==0


def test_fast_revision_carries_blockers_and_preserves_security(monkeypatch,tmp_path):
    s, phases = service(tmp_path, options(cycles=7))
    calls = simulate(monkeypatch,s,[
        plan(),verdict('fail',[FINDING]),verdict(),
        plan(FIXED),verdict(resolutions=[resolution()]),verdict(),
    ])
    context = s.preplan(b'baseline','task')
    assert FIXED in context
    assert len(calls)==6 and phases.count('DESIGN_REVIEW_SECURITY')==2
    assert FINDING['texte'] in calls[3][1] and '"id": "F1"' in calls[3][1]
    assert FINDING['texte'] in calls[4][1]
    assert 'REGISTRE DU CONTRÔLEUR' in calls[4][1]
    assert s.rows[-1]['blocking_open']==0
    assert '"statut": "resolved"' in s.rows[-1]['text']


@pytest.mark.parametrize('second', [
    verdict(),  # disappearance is not resolution
    verdict(resolutions=[resolution(proof='unjustified invented text')]),
    verdict(resolutions=[resolution(fid='F9')]),
    verdict(resolutions=[resolution(),resolution()]),
    verdict(resolutions=[resolution(state='open',proof='Still not covered by the plan')]),
    verdict(findings=[FINDING],resolutions=[resolution()]),
])
def test_previous_high_finding_cannot_be_silently_erased(monkeypatch,tmp_path,second):
    s,_ = service(tmp_path,options(cycles=9))
    calls = simulate(monkeypatch,s,[plan(),verdict('fail',[FINDING]),verdict(),plan(FIXED),second,verdict()])
    assert s.preplan(b'baseline','task')==''
    assert s.decision_required
    assert s.preplan_block_reason in ('design-review-invalid','design-findings-unresolved')
    assert len(calls)<=6


def test_closed_blocker_is_reopened_if_later_correction_loses_it(monkeypatch,tmp_path):
    s,_ = service(tmp_path,options('strict',cycles=2))
    sec = {'gravite':'critique','texte':'New route must not disclose private data.'}
    secured = PLAN+'\nReturn aggregate counters only; no personal data.'
    calls = simulate(monkeypatch,s,[
        plan(),verdict('fail',[FINDING]),verdict(),verdict(),
        plan(FIXED),verdict(resolutions=[resolution()]),verdict(),verdict('fail',[sec]),
        plan(secured),verdict('fail',resolutions=[resolution(state='open',proof='The clock correction was not retained.')]),
        verdict(),verdict(resolutions=[resolution('F2',proof='Return aggregate counters only; no personal data.')]),
    ])
    assert s.preplan(b'baseline','task')==''
    assert s.preplan_block_reason=='design-findings-unresolved'
    assert len(calls)==12
    assert FINDING['texte'] in calls[9][1]
    assert s.rows[-1]['blocking_open']==1


def test_missing_or_failed_independent_security_is_never_approved(monkeypatch,tmp_path):
    for response,reason in [(None,'design-review-unavailable'),(verdict('fail'),'design-findings-unresolved')]:
        s,_ = service(tmp_path,options(cycles=0))
        simulate(monkeypatch,s,[plan(),verdict(),response])
        assert not s.preplan(b'baseline','task')
        assert s.preplan_block_reason==reason


def test_strict_default_and_disabled_design():
    default = review_options({'DESIGN_REVIEW_ENABLED':'true'},MODEL)
    assert default['design_mode']=='strict'
    assert design.reviewers(default)==('design','requirements','security')
    assert design.session_budget(default)==9
    assert design.session_budget(options(cycles=0))==4
    assert design.session_budget(options(cycles=5))==7
    assert design.session_budget(options(cycles=5,DESIGN_REVIEW_FORMAT_RETRY="false"))==6
    assert design.session_budget(review_options({},MODEL))==0
    with pytest.raises(ValueError,match='invalid-dispatch-boolean'):
        options(DESIGN_REVIEW_FORMAT_RETRY='maybe')
    with pytest.raises(ValueError,match='mode-invalid'):
        options('unknown')
    with pytest.raises(ValueError,match='model-conflict'):
        options(DESIGN_REVIEW_MODEL_REQUIREMENTS='opencode/other')
    for flag in ('ECC_CODE_REVIEW_ENABLED','ECC_SECURITY_REVIEW_ENABLED','ECC_AGENTSHIELD_ENABLED',
                 'ECC_REVIEWS_FAIL_CLOSED','ACCEPTANCE_ENABLED','ECC_USE_TDD_WORKFLOW','ECC_TDD_REFACTOR'):
        with pytest.raises(ValueError,match='required-gates-disabled'):
            options(**{flag:'false'})


def test_invalid_or_truncated_plan_and_conflicting_verdicts_fail_closed():
    assert design.complete_plan(plan())==PLAN
    assert design.complete_plan(plan('x'* (design.MAX_PLAN+1))) is None
    assert design.complete_plan(plan()+ '\n'+plan()) is None
    assert design.complete_plan(plan()+'\nVERDICT: FAIL') is None
    ledger = design.Ledger()
    assert not ledger.review(verdict('fail',[FINDING])+'\n'+verdict(),'functional',PLAN,'contract')
    assert not ledger.review(verdict(findings=[{'gravite':'invalid','texte':'hidden blocker'}]),'functional',PLAN,'contract')
    assert not ledger.review('VERDICT_CONCEPTION: {"statut":"fail","statut":"pass","findings":[]}','functional',PLAN,'contract')
    assert not ledger.checks
    assert ledger.review(verdict('PASS',[dict(FINDING,gravite='ÉLEVÉ')]),'functional',PLAN,'contract')
    assert ledger.outstanding()[0].severity=='eleve'

def test_local_override_and_controller_process_criterion(tmp_path):
    from opencode_pipeline.acceptance import Criterion
    from opencode_pipeline.v2_review_policy import controller_criterion
    from scripts.v2_local_issue import dispatch_env

    envfile = tmp_path/'.env'
    envfile.write_text('DESIGN_REVIEW_MODE=strict\nDESIGN_REVIEW_ENABLED=true\n')
    env = dispatch_env({'DESIGN_REVIEW_MODE':'fast'},envfile,'159','false','true')
    assert review_options(env,MODEL)['design_mode']=='fast'
    criterion = Criterion(159,1,'Exécuter les revues ECC et AgentShield')
    assert controller_criterion(criterion,{},[]).status=='unmet'
    rows = [{'kind':k,'status':'COMPLETED'} for k in ('review','security','shield')]
    assert controller_criterion(criterion,{},rows).status=='met'
    assert controller_criterion(criterion,{},rows[:-1]).status=='unmet'


def alias_verdict(status='pass', findings=(), resolutions=()):
    return 'VERDICT_CONCEPTION: '+json.dumps({
        'statut':status, 'findings':list(findings), 'prior_findings_resolutions':list(resolutions)
    })


def test_issue159_wire_response_is_admitted_without_extra_inference(monkeypatch, tmp_path):
    # Exact shape and both low findings from the latest LIVE console report;
    # console chunks are reassembled before this fixture reaches the parser.
    live = 'VERDICT_CONCEPTION: {"statut":"pass","prior_findings_resolutions":[],"findings":[{"gravite":"faible","texte":"Plan §3 AC5 (test «ne modifie aucune tâche»): la séquence décrite «appelle `GET /api/stats/todos`, puis `after = GET /api/todos`; `expect(after.status).toBe(200); expect(after.body).toEqual(before.body);`» n\'asserte pas le statut/corps de la réponse stats. Un 404/500 sur `/api/stats/todos` passerait ce test (la liste restant inchangée). Lacune de test, corrigeable en dev en ajoutant l\'assertion de statut sur la réponse stats."},{"gravite":"faible","texte":"Plan §3 AC3/4 (test mélange): l\'assertion décrite est seulement `expect(res.body).toEqual({ total: 3, terminees: 1, en_cours: 2 })` sans `expect(res.status).toBe(200)`. Le statut 200 n\'est explicitement vérifié qu\'au test vide (AC1). Robustesse mineure, ajoutable à l\'écriture du test; aucun blocage de conception (endpoint GET pur, src/app.js:17-19 pattern GET existant confirmé)."}]}'
    s, phases = service(tmp_path, options(cycles=0))
    calls = simulate(monkeypatch,s,[plan(),live,verdict()])
    assert s.preplan(b'baseline','task')
    assert len(calls)==3
    assert phases[-1]=='DESIGN_REVIEW_SECURITY'
    assert s.rows[-1]['advisory_count']==2 and s.rows[-1]['blocking_open']==0
    assert 'exact keys statut, findings, resolutions' in calls[1][1]
    assert '"resolutions": []' in calls[1][1]


def test_alias_keeps_every_blocker_and_exact_resolution_proof():
    ledger = design.Ledger()
    assert ledger.review(alias_verdict('pass',[FINDING]),'functional',PLAN,'contract')
    assert len(ledger.outstanding())==1
    assert not ledger.review(alias_verdict(),'functional',FIXED,'contract')
    assert not ledger.review(alias_verdict(resolutions=[resolution(proof='invented resolution')]),'functional',FIXED,'contract')
    assert ledger.last_error=='design-review-resolution-proof-invalid'
    assert len(ledger.outstanding())==1
    assert ledger.review(alias_verdict(resolutions=[resolution()]),'functional',FIXED,'contract')
    assert not ledger.outstanding()


@pytest.mark.parametrize('body', [
    '{"statut":"pass","findings":[],"resolutions":[],"prior_findings_resolutions":[]}',
    '{"statut":"pass","findings":[],"prior_findings_resolutions":[{"id":"F1","statut":"resolved","preuve":"unknown ID"}]}',
    '{"statut":"pass","findings":[],"prior_findings_resolutions":null}',
    '{"statut":"pass","findings":[],"prior_findings_resolutions":[],"prior_findings_resolutions":[]}',
    '{"statut":"pass","findings":[],"other":[]}',
    '{"statut":"pass","findings":[{"gravite":"high","texte":"bad"}],"prior_findings_resolutions":[]}',
])
def test_alias_conflict_or_invalid_data_is_not_a_pass(body):
    ledger = design.Ledger()
    assert not ledger.review('VERDICT_CONCEPTION: '+body,'functional',PLAN,'contract')
    assert ledger.last_error.startswith('design-review-')
    assert not ledger.checks and not ledger.advisories


def test_single_format_retry_keeps_validated_roles_and_plan(monkeypatch,tmp_path):
    s,phases = service(tmp_path,options(cycles=0))
    calls = simulate(monkeypatch,s,[plan(),verdict(), 'VERDICT: PASS',alias_verdict()])
    assert s.preplan(b'baseline','task')
    assert [call[2]['command'] for call in calls]==['plan','code-review','security','security']
    assert calls[-1][1].startswith(calls[-2][1])
    assert calls[-1][2]==calls[-2][2]
    assert phases.count('DESIGN_PLAN')==phases.count('DESIGN_REVIEW_FUNCTIONAL')==1
    assert s.rows[-3]['kind']=='design_review_format_retry'
    assert s.rows[-3]['verdict']=='UNVERIFIABLE'
    assert s.rows[-1]['verdict']=='PASS'


@pytest.mark.parametrize('response,enabled', [
    ('VERDICT: PASS',False),
    ('VERDICT: FAIL',True),
    ('VERDICT: PASS\n[HIGH] blocker',True),
    ('VERDICT_CONCEPTION: {"statut":"fail",',True),
    ('VERDICT_CONCEPTION: {"statut":"pass","findings":[],"resolutions":[],"prior_findings_resolutions":[]}',True),
])
def test_design_no_retry_on_disabled_or_ambiguous_response(monkeypatch,tmp_path,response,enabled):
    s,_ = service(tmp_path,options(cycles=0,DESIGN_REVIEW_FORMAT_RETRY=str(enabled).lower()))
    calls = simulate(monkeypatch,s,[plan(),response])
    assert not s.preplan(b'baseline','task')
    assert len(calls)==2
    assert s.preplan_block_reason=='design-review-invalid'


def test_format_retry_never_repeats_or_reviews_new_plan(monkeypatch,tmp_path):
    s,_ = service(tmp_path,options(cycles=1))
    calls = simulate(monkeypatch,s,[plan(),'VERDICT: PASS',verdict(),'VERDICT: PASS'])
    assert not s.preplan(b'baseline','task')
    assert len(calls)==4
    assert s.preplan_block_reason=='design-review-invalid'
