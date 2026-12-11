"""Q8 cross-component synthetic rehearsal, not an execution adapter or PA proof.

Every issue, identity and termination callback is synthetic. Durable registries
are local to the evidence directory; no remote requests, no production state.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict
from pathlib import Path
from typing import Any

from benchmarks.parity import v2_profile
from opencode_pipeline import admission
from opencode_pipeline import origin_budget as budget
from opencode_pipeline.parallel_slots import (
    Attempt,
    Lease,
    SlotError,
    SlotPolicy,
    Slots,
)
from opencode_pipeline.v2_output_guard import inspect_export
from opencode_pipeline.v2_worktree_guard import pack_tree


class FixtureReader:
    def current_username(self) -> str:
        return 'pipeline-bot'

    def list_label_events(self, project: str, iid: int) -> list[dict]:
        return [{'id': 1, 'action': 'add', 'label': {'name': 'pa::released'},
                 'user': {'username': 'pa-bot', 'id': 42}, 'created_at': '2026-12-04T10:00:00Z'}]

    def list_system_notes(self, project: str, iid: int) -> list[dict]:
        return []

    def list_issues_by_label(self, project: str, label: str, updated_before: str | None = None) -> list[dict]:
        return []

    def search_pa_issues(self, project: str, stable_id: str) -> list[dict]:
        return []

    def get_issue(self, project: str, iid: int) -> dict | None:
        return issue_fixture() if iid == 2 else None

    def list_issue_notes(self, project: str, iid: int) -> list[dict]:
        return []

    def post_note(self, project: str, iid: int, body: str) -> None:
        raise ValueError('fixture-write-refused')


def issue_fixture() -> dict[str, Any]:
    body = 'Synthetic local acceptance fixture.'
    digest = hashlib.sha256(body.encode()).hexdigest()
    return {'iid': 2, 'state': 'opened', 'title': '[ISS-002][fixture] Example',
            'description': f'<!-- project-architect: project=PRJ-DEMO issue=ISS-002 revision=REV-1 contract=2 hash=sha256:{digest} -->\n\n{body}',
            'labels': ['pa::released', 'pa::demo', 'status::todo', 'repo::fixture'],
            'author': {'username': 'pa-bot', 'id': 42, 'state': 'active'}}


def rehearsal(root: Path) -> dict[str, Any]:
    root.mkdir(mode=0o700)
    checks: dict[str, bool] = {}
    result: dict[str, Any] = {'schema': 'v2-q8-cross-component/1', 'scope': 'synthetic-admission-staging-plans-slots-budget',
                              'status': 'INCONCLUSIVE', 'qualified': False, 'production_ready': False,
                              'runtime_executed': False, 'termination_proof': 'simulated', 'checks': checks}
    reader = FixtureReader()
    ctx = admission.AdmissionContext(reader, 'fixture', ('pa-bot',), ('id:42',), supported_repos=frozenset({'fixture'}))
    issue = issue_fixture()
    checks['pa_admission'] = admission.admission_decision(issue, ctx).outcome == 'admitted'
    checks['pa_tamper_refused'] = admission.admission_decision({**issue, 'description': issue['description']+'tamper'}, ctx).outcome == 'rejected'
    if not all(checks.values()):
        return result
    source = root / 'synthetic-input'
    source.mkdir(mode=0o700)
    (source/'canary.txt').write_text('public synthetic data\n')
    (source/'.git').mkdir()
    (source/'.env').write_text('SYNTHETIC_ONLY_NOT_A_SECRET')
    raw, staged = pack_tree(source)
    checks['staging'] = staged['excluded_count'] == 2 and set(staged['manifest']) == {'canary.txt'}
    export = inspect_export(raw, staged['manifest'], baseline_modes=staged['modes'])
    checks['export'] = export['ok'] is True and export['changed'] == [] and export['removed'] == []
    image, sec = 'sha256:'+'a'*64, 'b'*64
    plans = [v2_profile.parity_plan(image, 'fixture-dev', sec, '/synthetic/seccomp.json'),
             *[v2_profile.audit_plan(image, 'fixture-audit-'+str(n), sec, '/synthetic/seccomp.json') for n in (1, 2)]]
    mounts = [[argv[i+1] for i, arg in enumerate(argv) if arg == '--mount'] for argv in plans]
    checks['isolated_candidate_plans'] = (all(len(m) == 1 and m[0].startswith('type=volume,') for m in mounts)
                                         and len({m[0].split(',')[1] for m in mounts}) == 3
                                         and not mounts[0][0].endswith(',readonly')
                                         and all(m[0].endswith(',readonly') for m in mounts[1:])
                                         and all('--read-only' in argv and '--pull' in argv and '-v' not in argv for argv in plans))
    slot_dir, budget_dir = root/'slots', root/'budget'
    slot_dir.mkdir(mode=0o700)
    budget_dir.mkdir(mode=0o700)
    policy = SlotPolicy('fixture', ('fixture',), 1, 1)
    slots = Slots(slot_dir, policy)
    slots.initialize()
    ledger = budget.Store(budget_dir)
    ledger.initialize()
    key = budget.RootKey('gitlab', 'fixture.invalid', 'fixture', issue['iid'])
    ledger.enroll(key, 'synthetic-baseline')
    origin = budget.Origin(key, (issue['iid'],))
    limits = budget.Limits(2, 1, 1, 100)
    lease = Lease('fixture-run', 'fixture', issue['iid'])
    attempt = Attempt(lease.run_id, 'fixture-attempt')
    checks['slot_and_budget'] = (slots.claim(lease) == 'granted' and slots.request(attempt) == 'granted'
                                  and ledger.reserve(origin, attempt.attempt_id, 'test', 100, limits, mode='enforce').allowed)
    # Reopen both DBs to exercise persistence across a synthetic interruption.
    slots, ledger = Slots(slot_dir, policy), budget.Store(budget_dir)
    checks['duplicate_rejected'] = (slots.claim(lease) == 'duplicate' and slots.request(attempt) == 'duplicate'
                                     and ledger.reserve(origin, attempt.attempt_id, 'test', 100, limits, mode='enforce').duplicate)
    checks['budget_exhausted'] = not ledger.reserve(origin, 'other-attempt', 'test', 1, limits, mode='enforce').allowed
    try:
        slots.finish_attempt(attempt, lambda _: False)
    except SlotError:
        checks['slot_retained_without_proof'] = slots.counts() == (1, 1, 0)
    else:
        checks['slot_retained_without_proof'] = False
    try:
        ledger.reconcile(key, attempt.attempt_id, actor='fixture', reason='synthetic no proof', verified_stopped=lambda *_: False)
    except budget.OriginError:
        checks['budget_retained_without_proof'] = ledger.pending(key) == [(attempt.attempt_id, 100)]
    else:
        checks['budget_retained_without_proof'] = False
    # These callbacks simulate the host receipt; they cannot establish real quiescence.
    ledger.reconcile(key, attempt.attempt_id, actor='fixture', reason='simulated host stop', verified_stopped=lambda *_: True, observed_ms=70)
    slots.finish_attempt(attempt, lambda _: True)
    slots.finish_run(lease, lambda _: True)
    usage = ledger.usage(key)
    checks['simulated_reconciliation'] = slots.counts() == (0, 0, 0) and usage.pending == 0 and usage.ai_ms == 70 and usage.calls == 1
    result.update(status='PASS' if all(checks.values()) else 'INCONCLUSIVE', usage=asdict(usage),
                  slot_counts=list(slots.counts()), candidate_plans=plans)
    return result
