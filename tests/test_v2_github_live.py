"""Hosted LIVE reservation contracts; no network, Docker or inference."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from scripts import v2_github_live as live


@pytest.fixture
def context(monkeypatch, tmp_path):
    env = {'GITHUB_ACTIONS': 'true', 'RUNNER_ENVIRONMENT': 'github-hosted',
           'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REPOSITORY': 'owner/repo',
           'GITHUB_REF': live.BRANCH,
           'GITHUB_WORKFLOW_REF': 'owner/repo/.github/workflows/quality-v2-maintenance.yml@' + live.BRANCH,
           'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '1',
           'RUNNER_TEMP': str(tmp_path), 'V2_GITHUB_E2E_DAY': '2026-12-12'}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 12, tzinfo=UTC))
    monkeypatch.setattr(live, 'source', lambda: {'commit': 'a' * 40, 'tree': 'b' * 40})


class FakeApi:
    def __init__(self):
        self.refs = {}
        self.commits = {}
        self.calls = []

    def call(self, method, path, expected, body=None, *, missing_ok=False):
        self.calls.append((method, path))
        if method == 'POST' and path == 'git/commits':
            sha = f'{len(self.commits) + 1:040x}'
            row = {'sha': sha, 'message': body['message'], 'tree': {'sha': body['tree']},
                   'parents': [{'sha': parent} for parent in body['parents']]}
            self.commits[sha] = row
            return row
        if method == 'POST' and path == 'git/refs':
            if body['ref'] in self.refs:
                raise ValueError('github-live-api-status')
            row = {'ref': body['ref'], 'object': {'type': 'commit', 'sha': body['sha']}}
            self.refs[body['ref']] = row
            return row
        if method == 'PATCH' and path.startswith('git/refs/'):
            ref = 'refs/' + path.removeprefix('git/refs/')
            assert body['force'] is False
            if self.commits[body['sha']]['parents'] != [{'sha': self.refs[ref]['object']['sha']}]:
                raise ValueError('github-live-api-status')
            row = {'ref': ref, 'object': {'type': 'commit', 'sha': body['sha']}}
            self.refs[ref] = row
            return row
        if method == 'GET' and path.startswith('git/ref/'):
            ref = 'refs/' + path.removeprefix('git/ref/')
            if ref not in self.refs and not missing_ok:
                raise ValueError('github-live-api-status')
            return self.refs.get(ref, {})
        if method == 'GET' and path.startswith('git/commits/'):
            key = path.removeprefix('git/commits/')
            if key not in self.commits:
                raise ValueError('github-live-api-status')
            return self.commits[key]
        raise AssertionError((method, path, expected))


def test_daily_budget_and_replay(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', '500')
    receipt = live.reserve(api)
    assert receipt['metadata']['cap'] == 1000
    assert receipt['metadata']['budget'] == 500
    assert receipt['metadata']['day'] == '2026-12-12'
    with pytest.raises(ValueError, match='cap-or-replay'):
        live.reserve(api)
    monkeypatch.setenv('GITHUB_RUN_ID', '124')
    second = live.reserve(api)
    assert second['sha'] != receipt['sha']
    assert live.verify(api, second['sha'], second['metadata']['day']) == second
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    assert live.verify(api, receipt['sha'], receipt['metadata']['day']) == receipt
    monkeypatch.setenv('GITHUB_RUN_ID', '125')
    with pytest.raises(ValueError, match='cap-or-replay'):
        live.reserve(api)
    assert len(api.refs) == 1
    assert len(api.commits) == 2


@pytest.mark.parametrize('value', ['0', '6', '1001', 'x'])
def test_invalid_budget_refused(context, monkeypatch, value):
    api = FakeApi()
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', value)
    with pytest.raises(ValueError, match='github-live-budget'):
        live.reserve(api)
    assert not api.calls


def test_configurable_budget(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', '200')
    for n in range(5):
        monkeypatch.setenv('GITHUB_RUN_ID', str(123 + n))
        assert live.reserve(api)['metadata']['budget'] == 200
    monkeypatch.setenv('GITHUB_RUN_ID', '999')
    with pytest.raises(ValueError, match='cap-or-replay'):
        live.reserve(api)
    assert len(api.commits) == 5


def test_legacy_whole_day_reservation_not_replaced(context):
    api = FakeApi()
    day = '2026-12-12'
    ref = live.REF_PREFIX + day
    key = 'c' * 40
    api.refs[ref] = {'ref': ref, 'object': {'type': 'commit', 'sha': key}}
    api.commits[key] = {'sha': key, 'message': '{"schema":"v2-github-live-reservation/1"}'}
    with pytest.raises(ValueError, match='ledger-entry'):
        live.reserve(api)
    assert all(method == 'GET' for method, _ in api.calls)
    assert api.refs[ref]['object']['sha'] == key


def test_conflicting_append_does_not_overwrite_or_retry(context, monkeypatch):
    api = FakeApi()
    first = live.reserve(api)
    monkeypatch.setenv('GITHUB_RUN_ID', '124')
    original = api.call
    injected = False

    def race(method, path, expected, body=None, **kwargs):
        nonlocal injected
        if method == 'PATCH' and not injected:
            injected = True
            monkeypatch.setenv('GITHUB_RUN_ID', '125')
            live.reserve(api)
            monkeypatch.setenv('GITHUB_RUN_ID', '124')
        return original(method, path, expected, body, **kwargs)

    monkeypatch.setattr(api, 'call', race)
    with pytest.raises(ValueError, match='api-status'):
        live.reserve(api)
    rows = live._ledger(api, first['metadata']['day'])
    assert [row['run_id'] for _, row in rows] == ['125', '123']
    assert len(api.commits) == 3  # Orphaned losing commit never grants quota.


@pytest.mark.parametrize('operation', ['begin', 'require'])
@pytest.mark.parametrize('missing', ['directory', 'receipt'])
def test_missing_permit_fails_closed(context, tmp_path, operation, missing):
    directory = tmp_path / 'v2-live-permit'
    if missing == 'receipt':
        directory.mkdir(mode=0o700)
    with pytest.raises(ValueError, match='github-live-permit-missing'):
        getattr(live, operation)()
    assert not (directory / 'started').exists()
    assert not (directory / 'receipt.json').exists()
    assert directory.exists() is (missing == 'receipt')


def test_verify_remote_and_consume_once(context):
    api = FakeApi()
    receipt = live.reserve(api)
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    with pytest.raises(ValueError):
        live.require()
    assert live.begin() == receipt
    assert live.require() == receipt
    with pytest.raises(OSError):
        live.begin()
    with pytest.raises(OSError):
        live.install_receipt(receipt)


@pytest.mark.parametrize('field,value', [('GITHUB_RUN_ATTEMPT', '2'), ('GITHUB_EVENT_NAME', 'push'),
    ('GITHUB_REF', 'refs/heads/main'), ('RUNNER_ENVIRONMENT', 'self-hosted'), ('V2_GITHUB_E2E_DAY', '2026-12-11')])
def test_reject_wrong_context_before_api(context, monkeypatch, field, value):
    monkeypatch.setenv(field, value)
    api = FakeApi()
    with pytest.raises(ValueError):
        live.reserve(api)
    assert not api.calls


@pytest.mark.parametrize('change', ['run', 'commit', 'metadata', 'ref', 'day'])
def test_verify_rejects_substituted_proof(context, monkeypatch, change):
    api = FakeApi()
    receipt = live.reserve(api)
    if change == 'run':
        monkeypatch.setenv('GITHUB_RUN_ID', '124')
    elif change == 'commit':
        monkeypatch.setenv('GITHUB_SHA', 'c' * 40)
    elif change == 'metadata':
        api.commits[receipt['sha']]['message'] = '{}'
    elif change == 'ref':
        api.refs[receipt['metadata']['ref']]['object']['sha'] = 'f' * 40
    else:
        monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 13, 12, tzinfo=UTC))
    with pytest.raises(ValueError):
        live.verify(api, receipt['sha'], receipt['metadata']['day'])


@pytest.mark.parametrize('instant', [datetime(2026, 12, 12, 23, 59, tzinfo=UTC), datetime(2026, 12, 13, 0, tzinfo=UTC)])
def test_no_requests_into_unreserved_day(context, monkeypatch, instant):
    api = FakeApi()
    receipt = live.reserve(api)
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    live.begin()
    transport = Mock()
    guarded = live.guarded_transport(transport)
    monkeypatch.setattr(live, 'now', lambda: instant)
    with pytest.raises(ValueError):
        guarded(Mock(gateway='freellmapi', provider='groq'), 'test', {})
    transport.assert_not_called()


def test_midnight_reservation_and_crossing(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 59, 59, tzinfo=UTC))
    receipt = live.reserve(api)
    assert receipt['metadata']['days'] == ['2026-12-12', '2026-12-13']
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 13, 0, 1, tzinfo=UTC))
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    live.begin()
    send = Mock()
    route = Mock(gateway='freellmapi', provider='groq')
    live.guarded_transport(send)(route, 'test', {})
    send.assert_called_once_with(route, 'test', {})


def test_manual_authorization_has_no_date_barrier(context, monkeypatch):
    monkeypatch.setenv('V2_GITHUB_E2E_DAY', 'manual')
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 13, 12, tzinfo=UTC))
    assert live.reserve(FakeApi())['metadata']['day'] == '2026-12-13'


def test_crossing_reserves_both_days_even_if_no_calls(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 59, 59, tzinfo=UTC))
    receipt = live.reserve(api)
    assert len(api.refs) == 2
    assert len(receipt['sha'].split(',')) == 2
    monkeypatch.setenv('GITHUB_RUN_ID', '124')
    monkeypatch.setenv('V2_GITHUB_E2E_DAY', 'manual')
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 13, 12, tzinfo=UTC))
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', '950')
    live.reserve(api)
    monkeypatch.setenv('GITHUB_RUN_ID', '125')
    with pytest.raises(ValueError, match='cap-or-replay'):
        live.reserve(api)


def test_partial_two_day_reservation_burns_first_without_permit(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setenv('V2_GITHUB_E2E_DAY', 'manual')
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', '1000')
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 13, 12, tzinfo=UTC))
    live.reserve(api)
    monkeypatch.setenv('GITHUB_RUN_ID', '124')
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 59, 59, tzinfo=UTC))
    with pytest.raises(ValueError, match='cap-or-replay'):
        live.reserve(api)
    day = '2026-12-12'
    rows = live._ledger(api, day)
    assert len(rows) == 1 and rows[0][1]['budget'] == 1000
    with pytest.raises(ValueError):
        live.verify(api, rows[0][0], day)
    with pytest.raises(ValueError):
        live.reserve(api)


def test_hosted_quota_stays_anchored_and_capped_across_midnight(context, monkeypatch, tmp_path):
    api = FakeApi()
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', '7')
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 59, 59, tzinfo=UTC))
    receipt = live.reserve(api)
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    live.begin()
    route = live.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001)
    directory = tmp_path / 'quota'
    quota = live.campaign_quota(directory)
    quota.start_native_run('a' * 24, route, 'developer')
    for i in range(7):
        if i == 3:
            monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 13, 0, 1, tzinfo=UTC))
            quota = live.campaign_quota(directory)
        slot = quota.reserve(route, native=True, run_id='a' * 24, role='developer')
        assert slot.remaining == 6 - i
        quota.finish(slot, {'status': 'SYNTHETIC_PASS', 'http': 200,
                            'usage': {'total_tokens': 1}}, native=True)
    assert quota.seal_native_run('a' * 24, route, 'developer', 7)['attempts'] == 7
    assert quota.day() == '2026-12-12'
    assert quota.summary(route)['attempts'] == 7
    with pytest.raises(ValueError, match='quota-exhausted'):
        quota.reserve(route, native=True)


def test_hosted_quota_concurrent_writers_never_exceed_budget(tmp_path):
    route = live.Route('freellmapi', 'groq', 'openai/gpt-oss-20b', 'openai/gpt-oss-20b', 3001)
    directory = tmp_path / 'quota'
    live.CampaignQuota(directory, '2026-12-12', 7)

    def attempt(_):
        quota = live.CampaignQuota(directory, '2026-12-12', 7)
        try:
            return quota.reserve(route, native=True).remaining
        except ValueError as exc:
            assert str(exc) == 'gateway-local-quota-exhausted'
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(pool.map(attempt, range(24)))
    assert sorted(value for value in result if value is not None) == list(range(7))
    assert live.CampaignQuota(directory, '2026-12-12', 7).summary(route)['attempts'] == 7


def test_http_conflict_has_no_retry_or_redirect(context, monkeypatch):
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)
    session.request.return_value.status_code = 422
    monkeypatch.setattr(live.requests, 'Session', Mock(return_value=session))
    with pytest.raises(ValueError):
        live.Api('fake-token').call('POST', 'git/refs', 201, {})
    session.request.assert_called_once()
    assert session.request.call_args.kwargs['allow_redirects'] is False
    session.request.return_value.json.assert_not_called()


def test_receipt_tampering_refused(context):
    api = FakeApi()
    receipt = live.reserve(api)
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    live.begin()
    path = live._directory() / 'receipt.json'
    path.write_text(path.read_text().replace('"cap":1000', '"cap":100'))
    with pytest.raises(ValueError):
        live.require()


def test_protected_dispatch_workflow_wiring():
    workflow = (live.install.ROOT / '.github/workflows/quality-v2-maintenance.yml').read_text()
    old, new = workflow.split('  gateway-live-reserve:', 1)
    reserve, execute = new.split('  gateway-live-e2e:', 1)
    native = old.split('  gateway-native-live:', 1)[1]
    assert "inputs.live_gateway == 'omniroute' && inputs.confirm_free_only == true" in native
    assert 'GATEWAY: omniroute' in native
    assert 'V2_FREELLMAPI_MANUAL_LIVE' not in native
    assert "github.event_name == 'workflow_dispatch'" in reserve
    assert 'contents: write' in reserve and 'secrets.' not in reserve
    assert 'needs: gateway-live-reserve' in execute and 'contents: read' in execute
    assert 'contents: write' not in execute
    assert execute.index('scripts.v2_final_qualification') < execute.index('secrets.V2_GATEWAY_ENV_FILE')
    assert 'environment: v2-gateway-freellmapi' in execute
    assert 'V2_GATEWAY_API_KEY' not in execute and 'V2_GATEWAY_STATE_B64' not in execute


def _legacy_append(api, day, run, previous=None, budget=50):
    metadata = live._metadata(day, [day], budget)
    metadata.update(cap=100, run_id=run)
    entry = {'metadata': metadata, 'ledger_day': day, 'previous': previous}
    row = api.call('POST', 'git/commits', 201, {'message': live._message(entry),
                   'tree': metadata['tree'], 'parents': [previous or metadata['commit']]})
    ref = live.REF_PREFIX + day
    if previous is None:
        api.call('POST', 'git/refs', 201, {'ref': ref, 'sha': row['sha']})
    else:
        api.call('PATCH', 'git/refs/' + ref.removeprefix('refs/'), 200,
                 {'sha': row['sha'], 'force': False})
    return row['sha']


def test_mixed_cap_history_preserves_both_old_reservations(context, monkeypatch):
    api = FakeApi()
    day = '2026-12-12'
    first = _legacy_append(api, day, '101')
    second = _legacy_append(api, day, '102', first)
    receipt = live.reserve(api)
    assert receipt['metadata']['cap'] == 1000
    assert receipt['metadata']['budget'] == 50
    assert live.verify(api, receipt['sha'], day) == receipt
    rows = live._ledger(api, day)
    assert [key for key, _ in rows] == [receipt['sha'], second, first]
    assert sum(row['budget'] for _, row in rows) == 150
    monkeypatch.setenv('GITHUB_RUN_ID', '124')
    monkeypatch.setenv('V2_GITHUB_E2E_BUDGET', '850')
    live.reserve(api)
    monkeypatch.setenv('GITHUB_RUN_ID', '125')
    with pytest.raises(ValueError, match='cap-or-replay'):
        live.reserve(api)


@pytest.mark.parametrize('case', ['legacy-over-cap', 'legacy-after-new', 'legacy-budget-over-cap'])
def test_invalid_mixed_history_refused(context, case):
    api = FakeApi()
    day = '2026-12-12'
    if case == 'legacy-after-new':
        previous = live.reserve(api)['sha']
        _legacy_append(api, day, '101', previous)
    elif case == 'legacy-over-cap':
        previous = _legacy_append(api, day, '101', budget=60)
        _legacy_append(api, day, '102', previous, budget=50)
    else:
        _legacy_append(api, day, '101', budget=101)
    with pytest.raises(ValueError):
        live._ledger(api, day)
