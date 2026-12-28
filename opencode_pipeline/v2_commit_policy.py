"""V2 commit metadata: trusted operator identity and strict generated subject."""
from __future__ import annotations

import re
import unicodedata
from typing import Any

MAX_SUBJECT = 72
_SUBJECT = re.compile(r'(?:feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(?:\([^()\r\n]+\))?!?: \S.*')
_EMAIL = re.compile(r'[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+')


def printable(value: str) -> bool:
    return all(not unicodedata.category(ch).startswith('C') for ch in value)


def strict_subject(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    subject = value.strip(' \t\r\n')
    if not (0 < len(subject) <= MAX_SUBJECT and printable(subject) and _SUBJECT.fullmatch(subject)):
        return None
    return subject


def disabled_subject(title: object) -> str:
    """Documented deterministic fallback only when ECC generation is disabled."""
    if isinstance(title, str) and printable(title):
        normalized = ' '.join(title.split())
        if normalized:
            return 'chore: ' + normalized[:MAX_SUBJECT - len('chore: ')].rstrip()
    return 'chore: apply verified changes'


def identity(name: Any, email: Any) -> tuple[str, str] | None:
    if name in ('', None) and email in ('', None):
        return None
    if (not isinstance(name, str) or not isinstance(email, str)
            or not name.strip() or name != name.strip() or len(name) > 120
            or not printable(name) or any(ch in name for ch in '<>')
            or len(email) > 254 or not printable(email) or not _EMAIL.fullmatch(email)):
        raise ValueError('invalid-v2-git-identity')
    return name, email
