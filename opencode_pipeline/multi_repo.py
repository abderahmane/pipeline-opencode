"""V2-L13 option A: admission and isolated worker plans, not a live launcher.

No remote writes, process spawning or production activation in this module.
Only a trusted host controller may use the reservation API. Real mount,
network, service, cgroup and termination verification are still required.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import admission, repo_scope, statuses
from .issue_trust import is_allowed_user, parse_allowlist, provenance_problem
from .parallel_slots import Lease, SlotError, Slots


@dataclass(frozen=True)
class Worker:
    repo: str
    data: Path
    state: Path
    cache: Path
    agent_endpoint: str
    network: str
    cgroup: str


def validate_layout(workers: Sequence[Worker], registry: Path) -> None:
    if not 1 <= len(workers) <= 2:
        raise SlotError('un ou deux workers requis')
    for values in ([w.repo.casefold() for w in workers], [w.agent_endpoint for w in workers],
                   [w.network for w in workers], [w.cgroup for w in workers]):
        if any(not value or value != value.strip() for value in values) or len(set(values)) != len(values):
            raise SlotError('identité de worker partagée ou vide')
    groups = [PurePosixPath(w.cgroup) for w in workers]
    for i, group in enumerate(groups):
        if (not group.is_absolute() or group == PurePosixPath('/') or '..' in group.parts
                or str(group) != workers[i].cgroup
                or any(group == old or group in old.parents or old in group.parents for old in groups[:i])):
            raise SlotError('cgroups non canoniques ou imbriqués')
    paths = [registry, *(p for w in workers for p in (w.data, w.state, w.cache))]
    identities: set[tuple[int, int]] = set()
    for i, path in enumerate(paths):
        if not path.is_absolute() or path.resolve() != path or not path.is_dir():
            raise SlotError('répertoire non canonique ou absent')
        info = path.stat()
        key = (info.st_dev, info.st_ino)
        if key in identities or any(path == old or path in old.parents or old in path.parents for old in paths[:i]):
            raise SlotError('répertoires partagés ou imbriqués')
        identities.add(key)


def admissible(lease: Lease, context: admission.AdmissionContext) -> bool:
    """Fail closed even for legacy issues; WIP includes review (to_test)."""
    try:
        if not context.one_active_per_repo or context.supported_repos is None or lease.repo not in context.supported_repos:
            return False
        if not context.allowed_authors or not context.release_authors:
            return False
        issue = context.reader.get_issue(context.tracker_project, lease.iid)
        if not isinstance(issue, dict) or issue.get('iid') != lease.iid or not repo_scope.owns(issue, lease.repo, statuses.TODO):
            return False
        if issue.get('milestone') is not None:
            return False
        author = issue.get('author')
        names, ids = parse_allowlist(context.allowed_authors)
        if not isinstance(author, dict) or author.get('state') not in (None, 'active') or not is_allowed_user(author, names, ids):
            return False
        me = context.reader.current_username()
        if not isinstance(me, str) or not me.strip():
            return False
        events = context.reader.list_label_events(context.tracker_project, lease.iid)
        notes = context.reader.list_system_notes(context.tracker_project, lease.iid)
        if not isinstance(events, list) or not isinstance(notes, list) or any(not isinstance(row, dict) for row in events + notes):
            return False
        if provenance_problem(events, notes, names | {me.strip().lower()}, ids):
            return False
        if admission.admission_decision(issue, context).outcome not in {'admitted', 'unrelated'}:
            return False
        for status in (statuses.IN_PROGRESS, statuses.TO_TEST):
            rows = context.reader.list_issues_by_label(context.tracker_project, status)
            if not isinstance(rows, list):
                return False
            for row in rows:
                if not isinstance(row, dict):
                    return False
                repo = repo_scope.repo_label(row)
                if repo is None or not repo_scope.owns(row, repo, status) or repo == lease.repo:
                    return False
        return True
    except Exception:
        return False


class Coordinator:
    """Reserve one issue per repo, rechecking admission after the atomic claim."""

    def __init__(self, slots: Slots, workers: Sequence[Worker], context: admission.AdmissionContext) -> None:
        validate_layout(workers, slots.directory)
        if set(w.repo for w in workers) != set(slots.policy.repos) or slots.policy.tracker != context.tracker_project:
            raise SlotError('politique de dépôt/tracker incohérente')
        self.slots = slots
        self.workers = tuple(workers)
        self.context = context

    def claim(self, lease: Lease) -> str:
        validate_layout(self.workers, self.slots.directory)
        if not admissible(lease, self.context):
            return 'rejected'
        result = self.slots.claim(lease)
        if result != 'granted':
            return result
        if not admissible(lease, self.context):
            # This controller has not handed off any work; no worker was launched.
            self.slots.finish_run(lease, lambda _: True)
            return 'rejected'
        return 'granted'
