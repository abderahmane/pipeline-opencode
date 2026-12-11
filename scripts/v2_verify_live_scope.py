"""Check consistency of a trusted LIVE Actions summary; no production grant."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from opencode_pipeline.v2_acceptance_resume import TDD
from opencode_pipeline.v2_confinement import classify_name
from opencode_pipeline.v2_native_provider import ROUTES
from opencode_pipeline.v2_new_files import is_test_addition


def sha(value, n=64):
    return isinstance(value,str) and bool(re.fullmatch(r'[a-f0-9]{'+str(n)+'}',value))


def check(row: dict, tree: str, *, multifournisseur: bool=False, require_segmented: bool=False) -> dict:
    errors=[]
    def need(ok, reason):
        if not ok:
            errors.append(reason)
    need(sha(tree,40) and row.get('engine_tree')==tree and sha(row.get('engine_commit'),40),'engine-identity')
    need(row.get('mode')=='live' and row.get('provider_transport')=='native-opencode','live-native-transport')
    need(row.get('production_ready') is False,'pilot-only')
    need(row.get('status')=='PASS' and row.get('published') is True and row.get('issue_feedback')=='PASS' and
         sha(row.get('commit_before'),40) and row.get('commit_before')==row.get('base_commit') and
         sha(row.get('commit_after'),40) and row.get('commit_after')!=row.get('commit_before'),'publication-not-proven')
    need(row.get('tdd_status')==TDD and type(row.get('test_exit')) is int and row['test_exit']==0 and
         sha(row.get('tdd_frozen_sha256')) and type(row.get('tdd_frozen_count')) is int and row['tdd_frozen_count']>0,'tdd-or-tests')
    gates=row.get('final_gates',{})
    need(isinstance(gates,dict) and all(gates.get(k)=='PASS' for k in ('review','security','shield','acceptance_controller','scope_review')),'gates-not-proven')
    tested=row.get('tested_candidate_sha256')
    scope=row.get('semantic_scope',{})
    need(sha(tested) and row.get('scope_review_required') is True and isinstance(scope,dict) and
         scope.get('status')=='PASS' and scope.get('candidate_sha256')==tested and
         all(sha(scope.get(k)) for k in ('baseline_sha256','scope_evidence_sha256')) and
         isinstance(scope.get('model'),str) and scope['model'].split('/')[0] in ROUTES and
         bool(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+',scope['model'])) and
         type(scope.get('successful')) is int and type(scope.get('requests')) is int and
         0<scope['successful']<=scope['requests'],'scope-proof-not-bound')
    # Legacy summaries remain readable; a v2 proof must also bind its
    # complete deterministic segment list and global synthesis.
    if require_segmented:
        from opencode_pipeline.v2_semantic_scope import SCOPE_SCHEMA
        need(isinstance(scope,dict) and scope.get('schema')==SCOPE_SCHEMA,'segmented-scope-not-proven')
    if isinstance(scope,dict) and 'schema' in scope:
        from opencode_pipeline.v2_semantic_scope import (
            MAX_SCOPE_SEGMENTS,
            SCOPE_SCHEMA,
            digest,
            encoded,
        )
        segments=scope.get('segment_sha256')
        valid=(scope.get('schema')==SCOPE_SCHEMA and scope.get('policy') in ('DIFFERENTIAL','ADDITIVE_ONLY')
               and sha(scope.get('objective_sha256')) and sha(scope.get('contract_sha256'))
               and isinstance(segments,list) and 1<=len(segments)<=MAX_SCOPE_SEGMENTS
               and all(sha(v) for v in segments) and len(set(segments))==len(segments)
               and (sha(scope.get('synthesis_sha256')) if len(segments)>1 else scope.get('synthesis_sha256') is None))
        keys=('schema','baseline_sha256','candidate_sha256','objective_sha256','contract_sha256','policy','segment_sha256')
        need(valid and all(k in scope for k in keys) and digest(encoded({k:scope[k] for k in keys}))==scope.get('scope_evidence_sha256'),'scope-segment-proof-not-bound')
    files=row.get('actual_file_inventory',{})
    keys=('added','modified','removed','added_tests')
    valid_files=(isinstance(files,dict) and set(files)==set(keys) and all(
        isinstance(files[k],list) and all(isinstance(p,str) and classify_name(p)=='keep' for p in files[k]) and
        files[k]==sorted(set(files[k])) for k in keys))
    need(valid_files and row.get('file_inventory_status')=='VERIFIED_TESTED_CANDIDATE' and
         not files['removed'] and not set(files['added'])&set(files['modified']) and
         files['added_tests']==[p for p in files['added'] if is_test_addition(p)] and
         row.get('actual_new_files')==files['added'] and bool(files['added'] or files['modified']), 'file-inventory-not-proven')
    phases=row.get('phases',[])
    need(isinstance(phases,list) and all(p in phases for p in ('SEMANTIC_SCOPE','COMMIT','DRAFT_PASS')) and
         phases.index('SEMANTIC_SCOPE')<phases.index('COMMIT'),'scope-phase-not-observed')
    audits=row.get('native_audits',{})
    sessions=audits.get('sessions',[]) if isinstance(audits,dict) else []
    # Only completed, successful, passing audits of the FINAL tested archive.
    # An earlier pair or different candidate cannot qualify the final pair.
    def valid(a):
        return (isinstance(a,dict) and sha(tested) and a.get('candidate_sha256')==tested and
                a.get('verdict')=='PASS' and a.get('blocking') is False and
                isinstance(a.get('model'),str) and bool(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+',a['model'])) and
                a['model'].split('/')[0] in ROUTES and type(a.get('successful')) is int and a['successful']>0 and
                type(a.get('started_ns')) is int and type(a.get('ended_ns')) is int and 0<a['started_ns']<a['ended_ns'])
    valid_rows=[a for a in sessions if valid(a)] if isinstance(sessions,list) else []
    reviews=[a for a in valid_rows if a.get('kind')=='review' and a.get('slot')==61]
    security=[a for a in valid_rows if a.get('kind')=='security' and a.get('slot')==62]
    # The last successful sessions for this exact candidate must overlap.
    a,b=(reviews[-1],security[-1]) if reviews and security else ({},{})
    overlap=bool(a and b and max(a['started_ns'],b['started_ns'])<min(a['ended_ns'],b['ended_ns']))
    multiple=bool(overlap and a['model'].split('/')[0]!=b['model'].split('/')[0])
    need(overlap and audits.get('controller_overlap_observed') is True,'final-parallel-audits-not-proven')
    if multifournisseur:
        need(multiple,'final-multifournisseur-not-observed')
    return {'status':'PASS_REPORT_CONSISTENCY' if not errors else 'BLOCKED','errors':sorted(set(errors)),
            'scope':'live-scope-summary-consistency','engine_tree':tree,'final_parallel_overlap_observed':overlap,
            'multifournisseur_observed':multiple,'full_native_live_qualified':False,'production_ready':False,'pilot_only':True}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--summary',type=Path,required=True)
    p.add_argument('--engine-tree',required=True)
    p.add_argument('--require-multifournisseur',action='store_true')
    p.add_argument('--require-segmented',action='store_true')
    args=p.parse_args()
    try:
        if args.summary.stat().st_size>4*1024**2:
            raise ValueError('summary-too-large')
        row=json.loads(args.summary.read_bytes())
        if not isinstance(row,dict):
            raise ValueError('summary-not-object')
        result=check(row,args.engine_tree,multifournisseur=args.require_multifournisseur,require_segmented=args.require_segmented)
    except (OSError,ValueError,TypeError,KeyError):
        result={'status':'BLOCKED','reason':'invalid-summary','production_ready':False,'pilot_only':True}
    print(json.dumps(result,sort_keys=True))
    return int(result['status']!='PASS_REPORT_CONSISTENCY')

if __name__=='__main__':
    raise SystemExit(main())
