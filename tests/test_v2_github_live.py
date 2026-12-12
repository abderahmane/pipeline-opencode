"""Hosted LIVE reservation contracts; no network, Docker or inference."""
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

    def call(self, method, path, expected, body=None):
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
        if method == 'GET' and path.startswith('git/ref/'):
            return self.refs['refs/' + path.removeprefix('git/ref/')]
        if method == 'GET' and path.startswith('git/commits/'):
            return self.commits[path.removeprefix('git/commits/')]
        raise AssertionError((method, path, expected))


def test_atomic_day_reservation_never_reuses(context, monkeypatch):
    api = FakeApi()
    receipt = live.reserve(api)
    assert receipt['metadata']['cap'] == 100
    assert receipt['metadata']['day'] == '2026-12-12'
    monkeypatch.setenv('GITHUB_RUN_ID', '124')
    with pytest.raises(ValueError):
        live.reserve(api)
    assert len(api.refs) == 1
    assert len(api.commits) == 2
    assert all(method == 'POST' for method, _ in api.calls)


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
def test_no_requests_near_midnight_or_next_day(context, monkeypatch, instant):
    api = FakeApi()
    receipt = live.reserve(api)
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    live.begin()
    transport = Mock()
    guarded = live.guarded_transport(transport)
    monkeypatch.setattr(live, 'now', lambda: instant)
    with pytest.raises(ValueError):
        guarded(Mock(), 'test', {})
    transport.assert_not_called()


def test_accepts_reservation_with_more_than_one_hour(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 22, 59, 59, tzinfo=UTC))
    assert live.reserve(api)['metadata']['day'] == '2026-12-12'


def test_refuses_reservation_near_midnight(context, monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, tzinfo=UTC))
    with pytest.raises(ValueError, match='github-live-utc-window'):
        live.reserve(api)
    assert not api.calls


def test_verify_has_separate_45_minute_window(context, monkeypatch):
    api = FakeApi()
    receipt = live.reserve(api)
    day = receipt['metadata']['day']
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 14, 59, tzinfo=UTC))
    assert live.verify(api, receipt['sha'], day) == receipt
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 15, tzinfo=UTC))
    calls = len(api.calls)
    with pytest.raises(ValueError, match='github-live-utc-window'):
        live.verify(api, receipt['sha'], day)
    assert len(api.calls) == calls


def test_transport_preserves_five_minute_cutoff(context, monkeypatch):
    api = FakeApi()
    receipt = live.reserve(api)
    live.install_receipt(live.verify(api, receipt['sha'], receipt['metadata']['day']))
    live.begin()
    transport = Mock()
    route = Mock(gateway='freellmapi', provider='groq')
    guarded = live.guarded_transport(transport)
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 54, 59, tzinfo=UTC))
    guarded(route, 'test', {})
    monkeypatch.setattr(live, 'now', lambda: datetime(2026, 12, 12, 23, 55, tzinfo=UTC))
    with pytest.raises(ValueError, match='github-live-utc-window'):
        guarded(route, 'test', {})
    transport.assert_called_once_with(route, 'test', {})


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
    path.write_text(path.read_text().replace('"cap":100', '"cap":101'))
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
