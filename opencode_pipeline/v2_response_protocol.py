"""V2-only structured responses: formatting tolerance, never verdict tolerance."""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from opencode_pipeline.operational_limits import setting

from . import acceptance

MAX_RESPONSE = setting('v2_response_protocol.max_response', 128 * 1024)


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate-json-key')
        result[key] = value
    return result


def marker_pattern(marker: str) -> re.Pattern[str]:
    return re.compile(r'(?im)^[ \t]*(?:#{1,6}[ \t]+)?(?:\*\*)?' + re.escape(marker) + r'(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?')


def structured(text: str, marker: str) -> dict[str, Any] | None:
    """One exact marker and JSON object, or an isolated JSON object.

    Markdown/fences and multiline JSON are formatting only. Duplicate keys,
    conflicting markers, concatenated objects and trailing prose are refused.
    Free prose is never converted into a verdict.
    """
    if not isinstance(text, str) or len(text.encode()) > MAX_RESPONSE:
        return None
    matches = list(marker_pattern(marker).finditer(text))
    # Count noncanonical Markdown-prefixed markers too, so a conflicting
    # earlier verdict cannot be hidden in a block quote or list item.
    mentions = re.findall(r'(?im)^[ \t>#*_`-]*' + re.escape(marker) + r'\b', text)
    if len(matches)==len(mentions)==0:
        # Standalone JSON (possibly fenced) is just as unambiguous as a
        # labelled object. Do not extract an arbitrary object from prose.
        tail=text.strip()
    elif len(matches)==len(mentions)==1:
        tail=text[matches[0].end():].lstrip()
    else:
        return None
    fenced = re.match(r'```(?:json)?[ \t]*\r?\n', tail, re.I)
    if fenced:
        tail = tail[fenced.end():].lstrip()
    try:
        value, end = json.JSONDecoder(object_pairs_hook=unique_object).raw_decode(tail)
    except (ValueError, RecursionError):
        return None
    rest = tail[end:].strip()
    if rest not in ('', '```', '**', '**\n```', '```\n**') or not isinstance(value, dict):
        return None
    if fenced and '```' not in rest:
        return None
    # A standalone object cannot have a dangling close fence or bold marker.
    if not matches and not fenced and rest:
        return None
    return value


def explicit_negative(text: str) -> bool:
    """Recognize an explicit negative conclusion even under another label."""
    from .ecc import _parse_verdict
    return (_parse_verdict(text)=='FAIL' or bool(re.search(
        r'(?im)^[ \t>#*_`-]*(?:DECISION|SCOPE_VERDICT)[ *_`]*:[ *_`]*'
        r'(?:FAIL|REJECT(?:ED)?|BLOCK(?:ED)?|UNVERIFIABLE)\b',text)))


def may_retry_format(text: str, marker: str) -> bool:
    """Retry only absent contract, never reinterpret negative or conflicting output."""
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > MAX_RESPONSE:
        return False
    if re.search(r'(?i)\b' + re.escape(marker) + r'\b', text):
        return False
    # In particular no retry of an explicit failed / ambiguous gate or finding.
    from .v2_review_policy import classify
    policy=classify(text,'review')
    if policy.blocking or policy.advisory or policy.medium or policy.hard or explicit_negative(text):
        return False
    return not re.search(r'(?i)\b(?:fail(?:ed|ure)?|unmet|unverifiable|reject(?:ed)?|blocked|'
                         r'non.conforme|non.satisfait|refus[ée]?|[ée]chec|incertain|'
                         r'not\s+(?:met|approved|satisfied|verified)|waiting\s+for\s+confirmation|decision_required|operator\s+approval)\b', text)


def acceptance_verdict(text: str, criteria: Sequence[acceptance.Criterion]) -> list[acceptance.Judgement] | None:
    data = structured(text, 'VERDICT_CRITERES')
    if not data or set(data) != {'criteres'} or not isinstance(data['criteres'], list):
        return None
    expected = {c.cid for c in criteria}
    found: dict[str, tuple[str, str]] = {}
    for item in data['criteres']:
        if not isinstance(item, dict) or set(item) != {'id','statut','preuve'}:
            return None
        cid, status, proof = item['id'], item['statut'], item['preuve']
        if not isinstance(cid, str) or cid not in expected or cid in found or not isinstance(status, str) or not isinstance(proof, str):
            return None
        status = status.strip().lower()
        if status not in ('met','unmet','unverifiable') or len(proof) > 2000:
            return None
        if status == 'met' and len(proof.strip()) < 3:
            status, proof = 'unverifiable', 'aucune preuve fournie'
        found[cid] = status, proof.strip()
    if set(found) != expected:
        return None
    if explicit_negative(text) and all(status=='met' for status,_ in found.values()):
        return None
    return [acceptance.Judgement(c, *found[c.cid]) for c in criteria]


def plan_status(text: str) -> str:
    """Tolerate isolated Markdown wrappers, not an ambiguous go decision."""
    if not isinstance(text,str) or len(text.encode())>MAX_RESPONSE:
        return 'UNVERIFIABLE'
    prefix=r'(?im)^[ \t]*(?:#{1,6}[ \t]+)?[ *_`]*'
    if re.search(prefix+r'DECISION_REQUIRED\b',text) or re.search(r'(?i)\bWAITING FOR CONFIRMATION\b',text):
        return 'DECISION_REQUIRED'
    ready=re.findall(prefix+r'PLAN_READY[ *_`]*[ \t]*$',text)
    return 'PLAN_READY' if len(ready)==1 and not explicit_negative(text) else 'UNVERIFIABLE'
