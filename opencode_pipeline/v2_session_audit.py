"""Bounded page traversal for the observed API envelope; not provenance proof."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from opencode_pipeline.operational_limits import setting

MAX_PAGES = setting('v2_session_audit.max_pages', 128)
MAX_ROWS = setting('v2_session_audit.max_rows', 4096)


def collect_pages(fetch: Callable[[str | None], Any]) -> list[dict[str, Any]]:
    """Fetch until an empty terminal page or explicit null cursor.

    2.3.0 may return a next cursor even on a short page. Do not infer EOF
    from row count. A repeated cursor, duplicate record or missing envelope
    is an incomplete audit, not a successful truncation.
    """
    cursor: str | None = None
    cursors: set[str] = set()
    ids: set[str] = set()
    result: list[dict[str, Any]] = []
    for _ in range(MAX_PAGES):
        page = fetch(cursor)
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise ValueError("page-shape")
        rows = page["data"]
        nav = page.get("cursor")
        if not isinstance(nav, dict) or "next" not in nav:
            raise ValueError("cursor-missing")
        nxt = nav["next"]
        if nxt is not None and (not isinstance(nxt, str) or not nxt or len(nxt) > 8192):
            raise ValueError("cursor-invalid")
        if not rows and nxt is not None:
            raise ValueError("empty-page-with-cursor")
        for row in rows:
            sid = row.get("id") if isinstance(row, dict) else None
            if not isinstance(sid, str) or not sid or sid in ids:
                raise ValueError("row-id-invalid-or-duplicate")
            ids.add(sid)
            result.append(row)
            if len(result) > MAX_ROWS:
                raise ValueError("row-limit")
        if nxt is None:
            return result
        if nxt in cursors:
            raise ValueError("cursor-cycle")
        cursors.add(nxt)
        cursor = nxt
    raise ValueError("page-limit")


def active_empty(value: Any) -> bool:
    """Only the observed empty object is accepted, not an arbitrary falsey value."""
    return isinstance(value, dict) and set(value) == {"data"} and value["data"] == {}


def _completed_subagent_note(row: Any) -> bool:
    """A single completed subagent notification, without emitting its content."""
    if not isinstance(row, dict) or row.get('type') != 'synthetic':
        return False
    metadata = row.get('metadata')
    return (isinstance(metadata, dict)
            and metadata.get('source') == 'subagent'
            and metadata.get('state') == 'completed'
            and isinstance(metadata.get('childID'), str)
            and bool(metadata['childID']))


def terminal_succeeded(rows: Any, *, allow_notification: bool = False) -> bool:
    """Accept only a successful terminal idle in a well-formed native snapshot.

    The native asynchronous API persists an initial successful idle, then a
    completed-subagent notification on the orchestrator, then the terminal
    successful idle. Both idle rows must be successful, there must be no error,
    and a notification must be a single completed-subagent note before the
    terminal idle. Callers still reconcile the notification child and ledger.
    """
    if (not isinstance(rows, list) or not rows
            or any(not isinstance(row, dict) for row in rows)):
        return False
    if any(row.get('error') is not None or row.get('type') == 'error' for row in rows):
        return False
    idle = [index for index, row in enumerate(rows) if row.get('type') == 'idle']
    if not idle or any(rows[index].get('outcome') != 'succeeded' for index in idle):
        return False
    notes = [index for index, row in enumerate(rows) if row.get('type') == 'synthetic']
    if not allow_notification:
        return len(idle) == 1 and not notes
    if not notes:
        return len(idle) == 1
    # Exactly one completed-subagent notification, which may follow the idle
    # (historical capture), precede it (async completion), or sit between the
    # initial and terminal idle (genuine native snapshot). Only positions
    # adjacent to a successful idle are admitted; never search past messages.
    if len(notes) != 1 or not _completed_subagent_note(rows[notes[0]]):
        return False
    note = notes[0]
    if len(idle) == 1:
        # A single successful idle may lead the page (historical capture) or
        # sit immediately after the completed notification (async completion).
        return idle[0] == 0 or (idle[0] == 1 and note == 0)
    if len(idle) == 2:
        # Genuine native async snapshot: initial idle, notification, terminal
        # idle. The notification must lie strictly between the two idle rows.
        return idle[0] == 0 and idle[0] < note < idle[1]
    return False


_EVENT_TYPES = ('idle', 'assistant', 'user', 'synthetic', 'error', 'agent-switched', 'model-switched')
_EVENT_OUTCOMES = ('succeeded', 'failed', 'cancelled', 'aborted', 'interrupted', 'pending', 'running')


def _event_label(row: Any, field: str, allowed: tuple[str, ...]) -> str:
    value = row.get(field) if isinstance(row, dict) else None
    return value if isinstance(value, str) and value in allowed else 'other'


def reconcile(sessions: list[dict[str, Any]], messages: dict[str, list[dict[str, Any]]],
              ledger: list[dict[str, Any]], active: Any, *, phase: str) -> dict[str, Any]:
    """Reconcile observed store records with a separately acquired gateway ledger.

    Caller must acquire complete pages after quiescence. This pure check does
    not attest that acquisition, and never marks audit_qualified true.
    """
    from collections import Counter

    from .v2_ledger import digest

    errors: list[str] = []
    child_alias = {'tdd': 'developer', 'code-review': 'auditor'}.get(phase)
    if child_alias is None or not active_empty(active):
        errors.append('phase-or-active')
    roots = [s for s in sessions if 'parentID' not in s]
    if len(roots) != 1 or len(sessions) != 2:
        return {'consistent': False, 'reasons': ['session-inventory'], 'audit_qualified': False}
    root = roots[0]
    child = next(s for s in sessions if s is not root)
    if (child.get('parentID') != root.get('id') or set(messages) != {root.get('id'), child.get('id')}
            or not root.get('projectID') or child.get('projectID') != root.get('projectID')
            or not root.get('location') or child.get('location') != root.get('location')):
        errors.append('session-linkage')
    calls: Counter[tuple[str, str, str, str]] = Counter()
    texts: Counter[tuple[str, str]] = Counter()
    child_text = None
    notifications = []
    delegation_calls: list[dict[str, str]] = []
    attributed_title = 0
    unattributed = 0
    title_checks: dict[str, Any] = {}
    session_checks: dict[str, Any] = {}
    try:
        for session, alias in ((root, 'orchestrator'), (child, child_alias)):
            sid = session['id']
            rows = messages[sid]
            agent = 'pipeline-' + str(alias)
            identity_ok = (session['agent'] == agent and session['model']['id'] == alias
                           and session['model']['providerID'] == 'pipeline-budget' and session['outcome'] == 'succeeded')
            terminal_ok = terminal_succeeded(rows, allow_notification=session is root)
            idle = [index for index, row in enumerate(rows) if isinstance(row, dict) and row.get('type') == 'idle']
            session_checks['root' if session is root else 'child'] = {
                'identity': identity_ok, 'terminal': terminal_ok, 'row_count': len(rows),
                'row_types': [_event_label(row, 'type', _EVENT_TYPES) for row in rows[:32]],
                'idle_indices': idle[:32],
                'idle_outcomes': [_event_label(rows[index], 'outcome', _EVENT_OUTCOMES) for index in idle[:32]],
            }
            if not identity_ok or not terminal_ok:
                errors.append('identity-or-terminal')
            ids = [row['id'] for row in rows]
            if len(set(ids)) != len(ids):
                errors.append('message-duplicate')
            last_text = None
            for row in rows:
                if row['type'] == 'synthetic':
                    notifications.append((sid, row))
                if row['type'] != 'assistant':
                    continue
                if row['agent'] != agent or row['model']['id'] != alias or row['model']['providerID'] != 'pipeline-budget':
                    errors.append('message-identity')
                parts = row['content']
                text = ''.join(p['text'] for p in parts if p['type'] == 'text')
                texts[(str(alias), digest(text))] += 1
                if last_text is None:
                    last_text = text
                for part in parts:
                    if part['type'] == 'tool':
                        calls[(str(alias), part['id'], part['name'], digest(part['state']['input']))] += 1
                        if part['name'] == 'subagent':
                            if sid != root['id'] or part['state']['metadata']['sessionID'] != child['id']:
                                errors.append('tool-child-link')
                            else:
                                delegation_calls.append({'id': part['id'], 'arguments_sha256': digest(part['state']['input'])})
            if session is child:
                child_text = last_text
        if (len(notifications) != 1 or notifications[0][0] != root['id'] or not child_text
                or notifications[0][1]['metadata']['childID'] != child['id']
                or notifications[0][1]['metadata']['source'] != 'subagent'
                or notifications[0][1]['metadata']['state'] != 'completed'
                or notifications[0][1]['text'].count(child_text) != 1):
            errors.append('notification-link')
        attempts: dict[str, dict[str, Any]] = {}
        for event in ledger:
            bucket = attempts.setdefault(event['id'], {})
            if event['event'] not in ('request', 'result') or event['event'] in bucket:
                raise ValueError('ledger-duplicate')
            # Different requests may interleave (the title is asynchronous),
            # but a result must follow its own request in the trusted ledger.
            if event['event'] == 'result' and 'request' not in bucket:
                raise ValueError('ledger-result-before-request')
            bucket[event['event']] = event
        witnessed_calls: Counter[tuple[str, str, str, str]] = Counter()
        witnessed_texts: Counter[tuple[str, str]] = Counter()
        auxiliary = 0
        title_candidates = []
        for attempt in attempts.values():
            req, result = attempt['request'], attempt['result']
            alias = req['alias']
            if not isinstance(alias, str) or alias not in ('orchestrator', child_alias) or result['status'] != 'ok':
                errors.append('ledger-attempt')
                continue
            witnessed_texts[(alias, result['text_sha256'])] += 1
            for tool in result['tools']:
                witnessed_calls[(alias, tool['id'], tool['name'], tool['arguments_sha256'])] += 1
            if req['has_tools'] is False and alias == 'orchestrator' and not result['tools']:
                auxiliary += 1
                if req.get('title_prompt_sha256') is not None:
                    title_candidates.append((req, result))
        if calls != witnessed_calls or any(n != 1 for n in calls.values()):
            errors.append('tool-ledger-mismatch')
        if texts - witnessed_texts:
            errors.append('text-ledger-mismatch')
        # Match the title protocol, its original prompt and its result
        # to the independently read root session. Never subtract by count alone.
        extra = witnessed_texts - texts
        if title_candidates:
            users = [m for m in messages[root['id']] if m.get('type') == 'user']
            req, result = title_candidates[0]
            title = root.get('title')
            key = ('orchestrator', result['text_sha256'])
            # Diagnostic only: expose predicates, never the title or user text.
            # The title and main turns may race. No cross-attempt ordering
            # is guaranteed; the per-attempt order was validated above.
            title_checks = {
                'unique_candidate': len(title_candidates) == 1,
                'request_before_result': True,
                'single_user': len(users) == 1,
                'user_text_present': len(users) == 1 and isinstance(users[0].get('text'), str),
                'prompt_matches': len(users) == 1 and isinstance(users[0].get('text'), str)
                    and req['title_prompt_sha256'] == digest(users[0]['text']),
                'title_present': isinstance(title, str) and bool(title),
                'title_matches': isinstance(title, str) and bool(title) and digest(title) == key[1],
                'one_extra_response': extra[key] == 1,
                'no_assistant_collision': texts[key] == 0,
            }
            if all(title_checks.values()):
                del extra[key]
                attributed_title = 1
            else:
                errors.append('title-witness-mismatch')
        unattributed = sum(extra.values())
        if unattributed:
            errors.append('unattributed-request')
        if not attempts or not calls:
            errors.append('missing-witness')
    except (KeyError, TypeError, ValueError, AttributeError):
        errors.append('malformed-evidence')
        auxiliary = 0
    return {'consistent': not errors, 'reasons': sorted(set(errors)), 'auxiliary_candidates': auxiliary,
            'attributed_title_requests': attributed_title, 'unattributed_responses': unattributed,
            'title_checks': title_checks,
            **({'session_checks': session_checks} if errors else {}),
            'delegation_witness': delegation_calls[0] if not errors and len(delegation_calls) == 1 else None,
            'audit_qualified': False, 'scope': 'supplied-pages-and-ledger-only'}
