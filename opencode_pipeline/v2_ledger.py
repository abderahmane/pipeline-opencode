"""Trusted gateway evidence. Store outside the agent filesystem/network reach.

Append-only per-attempt events. Not a signature or a claim of host isolation.
Only digests and protocol identifiers are persisted, never prompts or tokens.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from .v2_contract import parse_json


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


# Exact system prompt fingerprint from both WP1 captures (OpenCode 2.3.0).
# This recognizes the observed initial-title protocol only; no fuzzy keywords.
TITLE_SYSTEM_SHA256 = 'a8382db91f60f816e5a7c3057edc771476ae817e2bd53273577e4bf4ab3add02'
TITLE_PREFIX = 'Here is the first message of the conversation:\n\n<message>\n'
TITLE_SUFFIX = '\n</message>\n\nReply with only the title.'


def title_prompt_digest(body: dict[str, Any], *, alias: str = 'orchestrator') -> str | None:
    """Fingerprint the original user prompt only for the exact observed title call."""
    if (set(body) != {'model', 'messages', 'stream', 'stream_options'}
            or body.get('model') != alias or body.get('stream') is not True
            or body.get('stream_options') != {'include_usage': True}):
        return None
    messages = body.get('messages')
    if not isinstance(messages, list) or len(messages) != 2:
        return None
    system, user = messages
    if (not isinstance(system, dict) or not isinstance(user, dict)
            or set(system) != {'role', 'content'} or set(user) != {'role', 'content'}
            or system['role'] != 'system' or user['role'] != 'user'
            or not isinstance(system['content'], str) or not isinstance(user['content'], str)
            or hashlib.sha256(system['content'].encode()).hexdigest() != TITLE_SYSTEM_SHA256):
        return None
    text = user['content']
    if not text.startswith(TITLE_PREFIX) or not text.endswith(TITLE_SUFFIX):
        return None
    original = text[len(TITLE_PREFIX):-len(TITLE_SUFFIX)]
    if not original or '<message>' in original or '</message>' in original:
        return None
    return digest(original)


class Ledger:
    def __init__(self, path: Path, run: str, phase: str):
        if phase not in ('tdd', 'code-review') or not run:
            raise ValueError('ledger-scope')
        self.path, self.run, self.phase = path, run, phase
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS evidence (run TEXT, phase TEXT, id TEXT, event TEXT, payload TEXT, PRIMARY KEY(run,phase,id,event))')

    def append(self, rid: str, event: str, value: dict[str, Any]) -> None:
        if event not in ('request', 'result'):
            raise ValueError('ledger-event')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO evidence VALUES (?,?,?,?,?)',
                       (self.run, self.phase, rid, event, json.dumps(value, sort_keys=True)))

    def rows(self) -> list[dict[str, Any]]:
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT id,event,payload FROM evidence WHERE run=? AND phase=? ORDER BY rowid',
                              (self.run, self.phase)).fetchall()
        return [{'id': rid, 'event': event, **json.loads(payload)} for rid, event, payload in rows]


class OutputWitness:
    """Aggregate OpenAI choice-0 text and fragmented tool calls, fail on ambiguity."""
    def __init__(self) -> None:
        self.text: list[str] = []
        self.calls: dict[int, dict[str, str]] = {}
        self.finished = False

    def feed(self, value: dict[str, Any]) -> None:
        for choice in value['choices']:
            if not isinstance(choice, dict) or choice.get('index') != 0 or self.finished:
                raise ValueError('ambiguous-choice')
            message = choice.get('delta', choice.get('message', {}))
            if not isinstance(message, dict):
                raise ValueError('message-shape')
            text = message.get('content')
            if text is not None:
                if not isinstance(text, str):
                    raise ValueError('content-shape')
                self.text.append(text)
            for i, call in enumerate(message.get('tool_calls') or []):
                index = call.get('index', i)
                if type(index) is not int or not 0 <= index < 128:
                    raise ValueError('call-index')
                row = self.calls.setdefault(index, {'id': '', 'name': '', 'arguments': ''})
                fn = call.get('function', {})
                for field, part in (('id', call.get('id')), ('name', fn.get('name')), ('arguments', fn.get('arguments'))):
                    if part is not None:
                        if not isinstance(part, str):
                            raise ValueError('call-fragment')
                        row[field] += part
            if choice.get('finish_reason') is not None:
                self.finished = True

    def result(self) -> dict[str, Any]:
        if not self.finished:
            raise ValueError('missing-finish')
        calls = []
        seen = set()
        for row in self.calls.values():
            args = parse_json(row['arguments'].encode())
            if not row['id'] or row['id'] in seen or not row['name'] or not isinstance(args, dict):
                raise ValueError('call-incomplete')
            seen.add(row['id'])
            calls.append({'id': row['id'], 'name': row['name'], 'arguments_sha256': digest(args)})
        return {'text_sha256': digest(''.join(self.text)), 'tools': calls}
