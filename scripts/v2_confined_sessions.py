"""Bounded capture protocol for synthetic runs; reconciliation on trusted host.

The live pages are obtained inside the agent namespace before its tmpfs is
removed. They are untrusted observations, not an independent store snapshot.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import urlencode

from opencode_pipeline.v2_session_audit import collect_pages, reconcile

MAX_CAPTURE = 8 * 1024 * 1024
# Fixed code embedded in the confined launcher, no host mount or caller command.
CAPTURE = r'''
def capture_session_pages():
 from urllib.parse import urlencode
 records=[]
 total=0
 def get(route):
  nonlocal total
  if len(records)>=128:raise ValueError('capture-count')
  code,data=invoke(['opencode','api','--standalone','GET',route],15)
  total+=len(data)
  if code or total>8*1024*1024:raise ValueError('capture-limit-or-exit')
  page=json.loads(data)
  records.append({'route':route,'page':page})
  return page
 def pages(route):
  cursor=None;seen=set();ids=set();rows=[]
  for _ in range(128):
   page=get(route+'?'+urlencode({'limit':20,**({'cursor':cursor} if cursor is not None else {})}))
   data=page['data'];nxt=page['cursor']['next']
   if not isinstance(data,list) or (nxt is not None and (not isinstance(nxt,str) or not nxt or len(nxt)>8192 or not data or nxt in seen)):
    raise ValueError('capture-page-shape')
   for row in data:
    sid=row['id']
    if not isinstance(sid,str) or not sid or sid in ids:raise ValueError('capture-duplicate')
    ids.add(sid);rows.append(row)
   if len(rows)>4096:raise ValueError('capture-row-limit')
   if nxt is None:return rows
   seen.add(nxt);cursor=nxt
  raise ValueError('capture-page-limit')
 import re
 sessions=pages('/api/session')
 if len(sessions)!=2:raise ValueError('capture-session-count')
 for row in sessions:
  sid=row['id']
  if not re.fullmatch(r'[A-Za-z0-9_-]{1,160}',sid):raise ValueError('capture-id')
  route='/api/session/'+sid
  if get(route).get('data')!=row:raise ValueError('capture-detail')
  pages(route+'/message')
 get('/api/session/active')
 return records
'''


def audit_capture(records: Any, ledger: list[dict[str, Any]], phase: str) -> dict[str, Any]:
    """Replay exact route sequence and pagination; discard raw model text.

    The first ledger pair is the separately issued detector control. Check it
    before removing it; no other canary event can be discarded.
    """
    report: dict[str, Any] = {'complete': False, 'consistent': False, 'audit_qualified': False,
                              'scope': 'live-agent-pages-host-reconciliation-not-independent-acquisition'}
    try:
        if not isinstance(records, list) or not 1 <= len(records) <= 128:
            raise ValueError('capture-inventory')
        encoded = json.dumps(records, ensure_ascii=False, allow_nan=False, sort_keys=True).encode()
        if len(encoded) > MAX_CAPTURE:
            raise ValueError('capture-size')
        report['capture_sha256'] = hashlib.sha256(encoded).hexdigest()
        offset = 0

        def get(route: str) -> Any:
            nonlocal offset
            if offset >= len(records):
                raise ValueError('capture-truncated')
            row = records[offset]
            offset += 1
            if not isinstance(row, dict) or set(row) != {'route', 'page'} or row['route'] != route:
                raise ValueError('capture-route')
            return row['page']

        def pages(route: str) -> list[dict[str, Any]]:
            return collect_pages(lambda cursor: get(route + '?' + urlencode(
                {'limit': 20, **({'cursor': cursor} if cursor is not None else {})})))

        sessions = pages('/api/session')
        if len(sessions) != 2:
            raise ValueError('capture-session-count')
        messages = {}
        for session in sessions:
            sid = session['id']
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,160}', sid):
                raise ValueError('capture-id')
            route = '/api/session/' + sid
            detail = get(route)
            if not isinstance(detail, dict) or detail.get('data') != session:
                raise ValueError('capture-detail')
            messages[sid] = pages(route + '/message')
        active = get('/api/session/active')
        if offset != len(records):
            raise ValueError('capture-extra-pages')
        if (len(ledger) < 2 or ledger[0].get('event') != 'request'
                or ledger[0].get('canary_hit') is not True or ledger[1].get('event') != 'result'
                or ledger[1].get('id') != ledger[0].get('id') or ledger[1].get('status') != 'canary-blocked'
                or any(r.get('canary_hit') is True for r in ledger[2:])):
            raise ValueError('capture-ledger-control')
        result = reconcile(sessions, messages, ledger[2:], active, phase=phase)
        report.update(result)
        report.update(complete=True, pages=offset, scope='live-agent-pages-host-reconciliation-not-independent-acquisition')
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        report['error'] = str(exc) if isinstance(exc, ValueError) and str(exc).startswith('capture-') else 'invalid-capture'
    return report
