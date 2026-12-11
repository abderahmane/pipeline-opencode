"""Redacted host observations; never convert them into a qualification proof."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .v2_recovery import durable

STAGES = {'development','tdd-write-tests','test-correction','tdd-refactor','review-correction'}


def generation_evidence(candidate: Path, out: Path, stage: str, order: int, model: str, hooks: bool, *, no_change: bool = False) -> dict:
    if stage not in STAGES or type(order) is not int or order < 1:
        raise ValueError('native-stage-invalid')
    row = {'stage':stage,'order':order,'model':model,'hooks':'NOT_REQUESTED' if not hooks else 'UNAVAILABLE'}
    # The producer's private journal records actual CLI/HTTP and hook observations.
    proof = candidate.parent/'evidence.json'
    if (candidate.parent.parent != out or not re.fullmatch('[a-f0-9]{24}',candidate.parent.name)
            or proof.is_symlink() or not proof.is_file() or proof.stat().st_size > 2*1024**2):
        return row
    data = json.loads(proof.read_bytes())
    if data.get('export_sha256') != hashlib.sha256(candidate.read_bytes()).hexdigest() or data.get('provider_transport')!='native-opencode':
        raise ValueError('native-stage-evidence-identity')
    row['export_sha256']=data['export_sha256']
    http=data.get('session',{}).get('http',{})
    for k in ('requests','successful'):
        if type(http.get(k)) is int and http[k]>=0:
            row[k]=http[k]
    obs=data.get('ecc_native_hooks',{})
    if hooks and obs.get('status') in ('OBSERVED','OBSERVED_INCOMPLETE'):
        row['hooks']=obs['status']
        if (stage == 'tdd-refactor' and no_change and obs['status'] == 'OBSERVED_INCOMPLETE'
                and obs.get('no_mutation_events') is True and obs.get('calls') == {}
                and all(re.fullmatch('[a-f0-9]{64}', str(obs.get(k,''))) for k in ('events_sha256','source_sha256'))):
            # A verified unchanged tree with an observed setup and no edit/write
            # events is not evidence of a successful write hook.
            row['hooks']='NOT_APPLICABLE_NO_CHANGES'
        for k in ('events_sha256','source_sha256'):
            if re.fullmatch('[a-f0-9]{64}',str(obs.get(k,''))):
                row[k]=obs[k]
        counts=obs.get('calls',{})
        if isinstance(counts,dict):
            row['hook_calls']={k:v for k,v in counts.items() if k in ('edit','write') and type(v) is int and v>=0}
    durable(candidate.parent/'stage.json',json.dumps({'stage':stage,'order':order},sort_keys=True).encode())
    return row


def audit_summary(rows: list) -> dict:
    """Actual successful sessions, plus measured overlap of controller tasks.

    Overlap does not imply simultaneous model inference or independent providers.
    """
    audited=[]
    for item in rows:
        if not isinstance(item,dict) or item.get('kind') not in ('review','security'):
            continue
        if item.get('status')!='COMPLETED' or type(item.get('successful')) is not int or item['successful']<1:
            continue
        model=item.get('model','')
        if not isinstance(model,str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,192}',model):
            continue
        row={k:item[k] for k in ('kind','model','successful')}
        if re.fullmatch('[a-f0-9]{64}',str(item.get('candidate_sha256',''))):
            row['candidate_sha256']=item['candidate_sha256']
        if item.get('verdict') in ('PASS','FAIL'):
            row['verdict']=item['verdict']
        if isinstance(item.get('policy'),dict):
            row['blocking']=item['policy'].get('blocking') is True
        if item.get('audit_slot') in (61,62) and all(type(item.get(k)) is int for k in ('started_ns','ended_ns')) and 0<item['started_ns']<item['ended_ns']:
            row.update(slot=item['audit_slot'],started_ns=item['started_ns'],ended_ns=item['ended_ns'])
        audited.append(row)
    overlap=any(max(a['started_ns'],b['started_ns'])<min(a['ended_ns'],b['ended_ns']) for a in audited if a.get('slot')==61 for b in audited if b.get('slot')==62)
    return {'sessions':audited,'controller_overlap_observed':overlap,'providers':sorted({r['model'].split('/')[0] for r in audited})}
