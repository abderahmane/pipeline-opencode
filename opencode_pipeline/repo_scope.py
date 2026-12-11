"""Strict single-repository identity for opt-in scoped recovery and V2-L13."""
from __future__ import annotations

import re
from collections.abc import Mapping

from . import statuses

_REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}')


def repo_label(issue: Mapping) -> str | None:
    labels = issue.get('labels')
    if not isinstance(labels, list) or any(not isinstance(label, str) for label in labels):
        return None
    repos = [label for label in labels if label.casefold().startswith('repo::')]
    if len(repos) != 1 or not repos[0].startswith('repo::'):
        return None
    name = repos[0][6:]
    return name if isinstance(name, str) and _REPO.fullmatch(name) else None


def owns(issue: Mapping, repo: str, status: str) -> bool:
    if not isinstance(issue, Mapping):
        return False
    iid = issue.get('iid')
    if (type(iid) is not int or iid <= 0 or issue.get('state') != 'opened'
            or repo_label(issue) != repo):
        return False
    labels = issue['labels']
    # Also refuse unknown competing labels in a configured status scope.
    status_labels = [label for label in labels if (label.casefold() in {s.casefold() for s in statuses.LABELS.all}
                     or label.casefold().startswith(tuple(s.casefold() for s in statuses.LABELS.scopes)))]
    return status_labels == [status]
