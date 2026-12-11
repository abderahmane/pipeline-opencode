"""Check two trusted Actions summary artifacts for acceptance-resume evidence.

This is a consistency check, not authentication of arbitrary JSON files, not
Docker qualification and never a production promotion. No provider/forge IO.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from opencode_pipeline.v2_acceptance_resume import REASONS, TDD


def check(blocked: dict, resumed: dict, tree: str, *, multifournisseur: bool=False) -> dict:
    errors=[]
    def need(ok, reason):
        if not ok:
            errors.append(reason)
    def sha(value,n=64):
        return isinstance(value,str) and bool(re.fullmatch(r'[a-f0-9]{'+str(n)+'}',value))
    need(sha(tree,40),'expected-engine-tree')
    for row in (blocked,resumed):
        need(row.get('engine_tree')==tree and sha(row.get('engine_commit'),40),'engine-identity')
        need(row.get('mode')=='live' and row.get('provider_transport')=='native-opencode','live-native-transport')
        need(row.get('production_ready') is False,'pilot-only')
        need(row.get('tdd_status')==TDD and row.get('test_exit')==0,'tdd-or-tests')
        need(sha(row.get('base_commit'),40) and row.get('base_commit')==row.get('commit_before'),'pinned-base')
        need(sha(row.get('tdd_frozen_sha256')) and type(row.get('tdd_frozen_count')) is int and row['tdd_frozen_count']>0,'frozen-tests')
    for key in ('issue','issue_project','project','target','base_commit','test_profile','tdd_frozen_sha256','tdd_frozen_count','acceptance_candidate_sha256'):
        need(blocked.get(key) is not None and blocked.get(key)==resumed.get(key),'binding-'+key)
    need(sha(blocked.get('acceptance_candidate_sha256')),'candidate-digest')
    need(blocked.get('status')=='BLOCKED' and blocked.get('reason') in REASONS and blocked.get('published') is False,'first-run-not-blocked-at-acceptance')
    need(blocked.get('acceptance_checkpoint_saved') is True and sha(blocked.get('acceptance_checkpoint_sha256')),'encrypted-checkpoint-not-proven')
    need(resumed.get('status')=='PASS' and resumed.get('published') is True and resumed.get('issue_feedback')=='PASS' and sha(resumed.get('commit_after'),40) and resumed.get('commit_after')!=resumed.get('commit_before'),'publication-not-proven')
    need(resumed.get('resumed_candidate') is True and resumed.get('development_called') is False and not resumed.get('native_generations'),'unexpected-development')
    phases=resumed.get('phases',[])
    need(isinstance(phases,list) and all(p in phases for p in ('ACCEPTANCE_RESUME','TDD_BASELINE','TDD_RED','TESTS','ECC_REVIEW','ECC_SECURITY','AGENTSHIELD','ACCEPTANCE','COMMIT','DRAFT_PUBLICATION','DRAFT_PASS')),'resume-phases-incomplete')
    need(isinstance(phases,list) and not set(phases)&{'DESIGN_PLAN','TDD_WRITE_TESTS','DEVELOPMENT','CORRECTION','REVIEW_CORRECTION','TDD_REFACTOR'},'generation-phase-observed')
    prior=resumed.get('prior_suite_exits')
    need(resumed.get('prior_suite_required') is True and isinstance(prior,list) and bool(prior) and all(type(x) is int and x==0 for x in prior),'prior-suite-not-proven')
    gates=resumed.get('final_gates',{})
    need(isinstance(gates,dict) and all(gates.get(k)=='PASS' for k in ('review','security','shield','acceptance_controller')),'gates-not-proven')
    reports=resumed.get('operation_reports',[])
    seen={(r.get('kind'),r.get('status')) for r in reports if isinstance(r,dict)} if isinstance(reports,list) else set()
    need({('tdd_baseline','PASS'),('tdd_red','FAIL'),('tests','PASS'),('prior_tests','PASS'),('acceptance_controller','PASS')}<=seen,'missing-test-report')
    audits=resumed.get('native_audits',{})
    sessions=audits.get('sessions',[]) if isinstance(audits,dict) else []
    def valid(r):
        return (isinstance(r,dict) and r.get('kind') in ('review','security') and isinstance(r.get('model'),str)
                and bool(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+',r['model']))
                and type(r.get('successful')) is int and r['successful']>0
                and type(r.get('started_ns')) is int and type(r.get('ended_ns')) is int
                and 0<r['started_ns']<r['ended_ns'])
    rows=[r for r in sessions if valid(r)] if isinstance(sessions,list) else []
    pairs=[(a,b) for a in rows for b in rows if a['kind']=='review' and b['kind']=='security' and a.get('slot')==61 and b.get('slot')==62 and max(a['started_ns'],b['started_ns'])<min(a['ended_ns'],b['ended_ns'])]
    need(bool(pairs) and audits.get('controller_overlap_observed') is True,'parallel-audit-evidence')
    multiple=any(a['model'].split('/')[0]!=b['model'].split('/')[0] for a,b in pairs)
    if multifournisseur:
        need(multiple,'multifournisseur-not-observed')
    if blocked.get('scope_review_required') is True or resumed.get('scope_review_required') is True:
        from scripts.v2_verify_live_scope import check as check_scope
        scope=check_scope(resumed,tree,multifournisseur=multifournisseur)
        need(resumed.get('tested_candidate_sha256')==resumed.get('acceptance_candidate_sha256'),'resumed-tested-candidate-binding')
        errors.extend(scope['errors'])
        multiple=scope['multifournisseur_observed']
    return {'status':'PASS_REPORT_CONSISTENCY' if not errors else 'BLOCKED', 'errors':sorted(set(errors)),
            'scope':'acceptance-resume-summary-consistency', 'engine_tree':tree,
            'controller_parallel_overlap_observed':bool(pairs),'multifournisseur_observed':multiple,
            'full_native_live_qualified':False,'production_ready':False,'pilot_only':True}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--blocked',type=Path,required=True)
    p.add_argument('--resumed',type=Path,required=True)
    p.add_argument('--engine-tree',required=True)
    p.add_argument('--require-multifournisseur',action='store_true')
    args=p.parse_args()
    def load(path):
        if path.stat().st_size>4*1024**2:
            raise ValueError('summary-too-large')
        row=json.loads(path.read_bytes())
        if not isinstance(row,dict):
            raise ValueError('summary-not-object')
        return row
    try:
        row=check(load(args.blocked),load(args.resumed),args.engine_tree,multifournisseur=args.require_multifournisseur)
    except (OSError,ValueError,TypeError,KeyError):
        row={'status':'BLOCKED','reason':'invalid-summary','production_ready':False,'pilot_only':True}
    print(json.dumps(row,sort_keys=True))
    return int(row['status']!='PASS_REPORT_CONSISTENCY')

if __name__=='__main__':
    raise SystemExit(main())
