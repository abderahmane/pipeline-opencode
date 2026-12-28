"""Bounded differential evidence for a read-only scope review.

A model verdict is a supplementary review, not a proof of semantic equivalence.
The host binds it to complete changed-file bytes and refuses incomplete evidence.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, cast

from opencode_pipeline.operational_limits import setting

from .v2_new_files import is_test_addition
from .v2_output_guard import validate_archive

PRESERVE_BEHAVIOR = (
    'Preserve existing externally observable behavior unless the issue explicitly authorizes changing it. '
    'This includes HTTP status/body, accepted and rejected inputs, side effects, errors and public APIs. '
    'A shared helper, refactor, or an advisory finding does not authorize changing an unrelated operation. '
    'Do not silently tighten or relax validation on an existing endpoint. Preserve frozen tests. '
    'When a requirement conflicts with this boundary, report the conflict rather than expanding scope.'
)


def file_inventory(baseline: dict, final: dict) -> dict:
    """Derive paths from checked manifests, not a plan or model narrative."""
    before, after = baseline['manifest'], final['manifest']
    old_modes, new_modes = baseline['modes'], final['modes']
    if set(before) != set(old_modes) or set(after) != set(new_modes):
        raise ValueError('scope-inventory-modes')
    added = sorted(set(after) - set(before))
    modified = sorted(p for p in set(before) & set(after)
                      if before[p] != after[p] or old_modes[p] != new_modes[p])
    return {'added': added, 'modified': modified, 'removed': sorted(set(before)-set(after)),
            'added_tests': [p for p in added if is_test_addition(p)]}


# Each evidence packet is bounded, never truncated. A global synthesis is
# mandatory for multiple packets. The controller recomputes all coverage at
# commit time, independently of the model. Bounds also cap provider cost.
MAX_SCOPE_SEGMENTS = setting('v2_semantic_scope.max_scope_segments', 8)
MAX_SEGMENT_BYTES = setting('v2_semantic_scope.max_segment_bytes', 24000)
MAX_CONTRACT_BYTES = setting('v2_semantic_scope.max_contract_bytes', 32000)
SCOPE_SCHEMA = 'v2-semantic-scope/2'


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value: object) -> bytes:
    from .v2_response_protocol import canonical_json
    return canonical_json(value).encode('utf-8')


def additive_policy(description: str) -> str:
    """Explicit narrowing only. No natural-language guess grants authority."""
    return 'ADDITIVE_ONLY' if re.search(r'(?im)^\s*V2_SCOPE_POLICY\s*:\s*ADDITIVE_ONLY\s*$', description) else 'DIFFERENTIAL'


def preserved_lines(before: bytes, after: bytes) -> bool:
    """Exact line subsequence, including whitespace and line endings; linear."""
    left = before.splitlines(keepends=True)
    remaining = iter(after.splitlines(keepends=True))
    return all(any(line == old for line in remaining) for old in left)


def _pieces(text: str | None) -> list[dict[str, Any]]:
    """Lossless Unicode fragments with byte offsets, including long lines."""
    if text is None:
        return []
    if not text:
        return [{'offset':0,'text':''}]
    result: list[dict[str, Any]] = []
    index, offset = 0, 0
    while index < len(text):
        # 6 JSON bytes per character in the worst case. Usually much less.
        end = min(len(text), index + 5000)
        while len(encoded(text[index:end])) > 7000:
            end = index + max(1,(end-index)//2)
        chunk = text[index:end]
        result.append({'offset':offset,'text':chunk})
        offset += len(chunk.encode('utf-8'))
        index = end
        if len(result)>MAX_SCOPE_SEGMENTS*4:
            raise ValueError('scope-segment-budget')
    return result


def scope_plan(baseline: bytes, candidate: bytes, policy: str = 'DIFFERENTIAL') -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Complete, deterministic changed-file coverage and objective invariants.

    Does not claim equivalence: even insertions can change behavior. The
    explicit additive policy forbids deleting/replacing original source lines.
    """
    if policy not in ('DIFFERENTIAL','ADDITIVE_ONLY'):
        raise ValueError('scope-policy-invalid')
    from .v2_test_profiles import protected_edit
    old = {e.name:e for e in validate_archive(baseline) if e.data is not None}
    new = {e.name:e for e in validate_archive(candidate) if e.data is not None}
    paths = sorted(p for p in set(old)|set(new) if old.get(p)!=new.get(p))
    if not paths or set(old)-set(new):
        raise ValueError('scope-objective-violation')
    # Both maps contain only entries with non-None data (regular files).
    if sum(len(cast(bytes, old[p].data)) if p in old else 0 for p in paths)+sum(len(cast(bytes, new[p].data)) for p in paths)>MAX_SCOPE_SEGMENTS*MAX_SEGMENT_BYTES:
        raise ValueError('scope-segment-budget')
    facts: list[dict[str, Any]] = []
    fragments: list[dict[str, Any]] = []
    for path in paths:
        a,b = old.get(path),new[path]
        if a and (a.mode!=b.mode or protected_edit(path) or is_test_addition(path)):
            raise ValueError('scope-objective-violation')
        before = cast(bytes, a.data) if a else None
        after = cast(bytes, b.data)
        if b'\0' in (before or b'') or b'\0' in after:
            raise ValueError('scope-evidence-unavailable')
        try:
            left = before.decode('utf-8') if before is not None else None
            right = after.decode('utf-8')
        except UnicodeError as exc:
            raise ValueError('scope-evidence-unavailable') from exc
        retained = preserved_lines(before,after) if before is not None else None
        if policy=='ADDITIVE_ONLY' and a and not retained:
            raise ValueError('scope-objective-violation')
        fact = {'path':path,'before_sha256':digest(before) if before is not None else None,
                'after_sha256':digest(after),'before_bytes':len(before) if before is not None else None,'after_bytes':len(after),
                'before_mode':a.mode if a else None,'after_mode':b.mode,'original_lines_retained':retained}
        facts.append(fact)
        metadata={'before_mode':a.mode if a else None,'after_mode':b.mode,'original_lines_retained':retained}
        whole = {'path':path,'before':left,'after':right,'before_offset':0 if a else None,'after_offset':0,**metadata}
        if len(encoded(whole))<=MAX_SEGMENT_BYTES-1024:
            fragments.append(whole)
        else:
            left_parts,right_parts=_pieces(left),_pieces(right)
            for i in range(max(len(left_parts),len(right_parts))):
                x,y=(left_parts[i] if i<len(left_parts) else None),(right_parts[i] if i<len(right_parts) else None)
                fragments.append({'path':path,'before':x['text'] if x else None,'after':y['text'] if y else None,
                                  'before_offset':x['offset'] if x else None,'after_offset':y['offset'] if y else None,**metadata})
        if len(fragments)>MAX_SCOPE_SEGMENTS*1000 or len(facts)>MAX_SEGMENT_BYTES//200:
            raise ValueError('scope-segment-budget')
    objective={'policy':policy,'files':facts,'removed':[], 'existing_tests_and_protected_files_unchanged':True}
    objective_sha=digest(encoded(objective))
    if len(encoded(objective))>MAX_SEGMENT_BYTES:
        raise ValueError('scope-segment-budget')
    groups: list[list[dict[str, Any]]] = []
    group: list[dict[str, Any]] = []
    for fragment in fragments:
        if len(encoded(group+[fragment])) > MAX_SEGMENT_BYTES-512:
            if not group:
                raise ValueError('scope-segment-budget')
            groups.append(group)
            group=[]
        group.append(fragment)
    if group:
        groups.append(group)
    if len(groups)>MAX_SCOPE_SEGMENTS:
        raise ValueError('scope-segment-budget')
    packets: list[dict[str, Any]] = [{'index':i+1,'count':len(groups),'objective_sha256':objective_sha,'changed_files':group}
             for i,group in enumerate(groups)]
    # Reassemble every original and candidate byte independently. This is a
    # host proof of complete coverage, not a model assertion.
    for fact in facts:
        rows=[f for f in fragments if f['path']==fact['path']]
        for side in ('before','after'):
            size=fact[side+'_bytes']
            expected=fact[side+'_sha256']
            pos=0
            h=hashlib.sha256()
            seen=False
            for row in rows:
                if row[side] is None:
                    continue
                chunk=row[side].encode('utf-8')
                if row[side+'_offset']!=pos:
                    raise ValueError('scope-coverage-invalid')
                h.update(chunk)
                pos+=len(chunk)
                seen=True
            if (size is None and seen) or (size is not None and (not seen or pos!=size or h.hexdigest()!=expected)):
                raise ValueError('scope-coverage-invalid')
    if any(len(encoded(packet))>MAX_SEGMENT_BYTES for packet in packets):
        raise ValueError('scope-segment-budget')
    return objective, packets


def plan_binding(baseline: bytes, candidate: bytes, objective: dict[str, Any], packets: list[dict[str, Any]], contract_sha: str) -> dict[str, Any]:
    if not isinstance(contract_sha,str) or not re.fullmatch(r'[a-f0-9]{64}',contract_sha):
        raise ValueError('scope-contract-invalid')
    result: dict[str, Any] = {'schema':SCOPE_SCHEMA,'baseline_sha256':digest(baseline),'candidate_sha256':digest(candidate),
            'objective_sha256':digest(encoded(objective)), 'contract_sha256':contract_sha,
            'policy':objective['policy'],'segment_sha256':[digest(encoded(p)) for p in packets]}
    result['scope_evidence_sha256']=digest(encoded(result))
    return result


def packet_paths(packet: dict[str, Any]) -> list[str]:
    return sorted({r['path'] for r in packet['changed_files']})


def source_quote_ok(quote: object, contents: list[str | None]) -> bool:
    """Machine-checkable literal source references, not proof of equivalence."""
    texts=[v for v in contents if v is not None]
    if not texts:
        return quote is None
    if not any(texts):
        return quote == ''
    if not isinstance(quote,str) or not min(8,max(map(len,texts)))<=len(quote)<=200:
        return False
    if any(t.strip() for t in texts) and not quote.strip():
        return False
    return any(quote in t for t in texts)


def structured_verdict(text: str, evidence_sha: str, paths: list[str], packet: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]]]:
    from .v2_response_protocol import explicit_negative, structured
    data=structured(text,'SCOPE_RESULT')
    if not data or set(data)!={'verdict','evidence_sha256','findings'} or data['evidence_sha256']!=evidence_sha:
        return 'UNVERIFIABLE',[]
    value=data['verdict']
    if value=='FAIL':
        # An explicit bound refusal is decisive even when supporting quotes
        # are incomplete. Never turn it into a retryable ambiguous approval.
        return 'FAIL',[]
    if not isinstance(value, str) or value not in ('PASS','UNVERIFIABLE') or not isinstance(data['findings'],list):
        return 'UNVERIFIABLE',[]
    findings=data['findings']
    seen=set()
    keys={'path','proof'} | ({'before_quote','after_quote'} if packet is not None else set())
    for f in findings:
        if (not isinstance(f,dict) or set(f)!=keys or not isinstance(f['path'],str)
                or f['path'] not in paths or f['path'] in seen or not isinstance(f['proof'],str)
                or not 12<=len(f['proof'].strip())<=1000
                or f['proof'].strip()=='concrete original/candidate comparison'):
            return 'UNVERIFIABLE',[]
        if packet is not None:
            fragments=[r for r in packet['changed_files'] if r['path']==f['path']]
            if not all(source_quote_ok(f[side+'_quote'],[r[side] for r in fragments]) for side in ('before','after')):
                return 'UNVERIFIABLE',[]
        seen.add(f['path'])
    if seen!=set(paths):
        return 'UNVERIFIABLE',[]
    # A general ECC negative verdict cannot be overridden by a scoped PASS.
    from .v2_review_policy import classify
    if value=='PASS' and (explicit_negative(text) or classify(text,'review').blocking):
        return 'UNVERIFIABLE',[]
    return value,sorted(findings,key=lambda f:f['path'])


def valid_session(row: dict[str, Any]) -> bool:
    return (row.get('status')=='COMPLETED' and isinstance(row.get('model'),str)
            and bool(re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.:/-]+',row['model']))
            and type(row.get('requests')) is int and type(row.get('successful')) is int
            and bool(0<row['successful']<=row['requests']))


def synthesis_packet(binding: dict[str, Any], objective: dict[str, Any], proofs: list[dict[str, Any]]) -> dict[str, Any]:
    packet={'scope_evidence_sha256':binding['scope_evidence_sha256'],'objective':objective,'segment_proofs':proofs}
    if len(encoded(packet))>MAX_SEGMENT_BYTES:
        raise ValueError('scope-segment-budget')
    return packet


def verify_scope(baseline: bytes, candidate: bytes, scope: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """Recompute complete coverage and validate each native result before commit."""
    try:
        if scope.get('status')!='PASS' or scope.get('schema')!=SCOPE_SCHEMA:
            return False
        objective,packets=scope_plan(baseline,candidate,scope['policy'])
        binding=plan_binding(baseline,candidate,objective,packets,scope['contract_sha256'])
        if any(scope.get(k)!=v for k,v in binding.items()):
            return False
        # Last aggregate is authoritative for the final candidate only. No
        # older partial success, retry or candidate can substitute for it.
        aggregates=[i for i,r in enumerate(rows) if r.get('kind')=='scope_review']
        if not aggregates:
            return False
        end=aggregates[-1]
        start=aggregates[-2]+1 if len(aggregates)>1 else 0
        final=rows[end]
        if not valid_session(final) or final.get('verdict')!='PASS' or any(final.get(k)!=v for k,v in binding.items()):
            return False
        if any(scope.get(k)!=final.get(k) for k in ('model','requests','successful','synthesis_sha256')):
            return False
        selected=[r for r in rows[start:end] if r.get('kind') in ('scope_segment','scope_synthesis')]
        expected_count=len(packets)+int(len(packets)>1)
        if len(selected)!=expected_count:
            return False
        proofs=[]
        for packet,row in zip(packets,selected[:len(packets)], strict=True):
            sha=digest(encoded(packet))
            if (row.get('kind')!='scope_segment' or row.get('packet_sha256')!=sha or row.get('candidate_sha256')!=binding['candidate_sha256'] or
                    row.get('scope_evidence_sha256')!=binding['scope_evidence_sha256'] or not valid_session(row) or row['model']!=final['model'] or row.get('verdict')!='PASS'):
                return False
            value,findings=structured_verdict(row.get('text',''),sha,packet_paths(packet),packet)
            if value!='PASS':
                return False
            proofs.append({'packet_sha256':sha,'findings':findings})
        if len(packets)>1:
            row=selected[-1]
            sha=digest(encoded(synthesis_packet(binding,objective,proofs)))
            if (row.get('kind')!='scope_synthesis' or row.get('packet_sha256')!=sha or row.get('candidate_sha256')!=binding['candidate_sha256'] or
                    row.get('scope_evidence_sha256')!=binding['scope_evidence_sha256'] or not valid_session(row) or row['model']!=final['model'] or row.get('verdict')!='PASS' or scope.get('synthesis_sha256')!=sha):
                return False
            if structured_verdict(row.get('text',''),sha,[f['path'] for f in objective['files']])[0]!='PASS':
                return False
        elif scope.get('synthesis_sha256') is not None:
            return False
        return bool(final['requests']==sum(r['requests'] for r in selected) and final['successful']==sum(r['successful'] for r in selected))
    except (ValueError,KeyError,TypeError,AttributeError,UnicodeError):
        return False
