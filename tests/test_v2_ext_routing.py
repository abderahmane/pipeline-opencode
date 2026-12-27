import copy
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest

from scripts import v2_ext_routing as routing

NOW = int(datetime(2026, 12, 15, 12, tzinfo=UTC).timestamp())


def request(purpose='private-issue', calls=12):
    return {'purpose': purpose, 'campaign_id': 'a' * 64, 'account_sha256': 'b' * 64,
            'scope_sha256': 'c' * 64, 'calls': calls, 'confirm_free_only': True,
            'authorize_external_processing': True}


def quotes(purpose='private-issue'):
    models = routing.models_for(purpose)
    return [{'model': model, 'account_sha256': 'b' * 64, 'observed_at': NOW,
             'expires_at': NOW + 300, 'evidence_sha256': 'd' * 64,
             'tiers': [{'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0,
                        'request': 0}]} for model in models]


def preview(purpose='private-issue', calls=12, now=NOW):
    return routing.preview(request(purpose, calls), quotes(purpose), now=now)


def test_private_roles_and_shared_phase_budget():
    plan = preview()
    assert plan['role_models'] == {'orchestrator': 'groq/openai/gpt-oss-20b',
                                  'developer': 'groq/openai/gpt-oss-20b',
                                  'auditor': 'groq/openai/gpt-oss-120b'}
    assert plan['reserved_calls'] == 48
    assert plan['automatic_fallback'] is False and plan['free_proven'] is False
    assert plan['production_ready'] is False
    assert plan['transport'] == 'freellmapi-private'


def test_direct_scope_only_developer():
    plan = preview('public-edit', 6)
    assert plan['role_models'] == {'developer': 'opencode/big-pickle'}
    assert plan['reserved_calls'] == 6
    assert plan['transport'] == 'opencode-native'
    assert not plan['audit_independence_proven']


@pytest.mark.parametrize('change', [
    {'purpose': 'auto'}, {'purpose': 'omniroute'}, {'calls': True}, {'calls': 13},
    {'calls': 3}, {'confirm_free_only': False}, {'authorize_external_processing': False},
    {'account_sha256': 'secret'}, {'scope_sha256': 'x'}, {'campaign_id': 'x'}, {'fallback': True},
])
def test_invalid_request(change):
    with pytest.raises(ValueError):
        routing.preview({**request(), **change}, quotes(), now=NOW)


@pytest.mark.parametrize('field,value', [
    ('input', 1), ('output', None), ('cache_read', False), ('cache_write', '0'),
    ('request', -1), ('input', float('nan')),
])
def test_nonzero_unknown_or_untyped_tariff(field, value):
    q = quotes()
    q[0]['tiers'][0][field] = value
    with pytest.raises(ValueError):
        routing.preview(request(), q, now=NOW)


@pytest.mark.parametrize('variant', ['missing', 'duplicate', 'foreign', 'future', 'expired', 'long', 'account', 'empty', 'missing-price'])
def test_invalid_quote_inventory(variant):
    q = quotes()
    if variant == 'missing':
        q.pop()
    elif variant == 'duplicate':
        q.append(copy.deepcopy(q[0]))
    elif variant == 'foreign':
        q[0]['model'] = 'omniroute/auto'
    elif variant == 'future':
        q[0]['observed_at'] = NOW + 1
    elif variant == 'expired':
        q[0]['expires_at'] = NOW
    elif variant == 'long':
        q[0]['expires_at'] = NOW + 3600
    elif variant == 'account':
        q[0]['account_sha256'] = 'f' * 64
    elif variant == 'empty':
        q[0]['tiers'] = []
    elif variant == 'missing-price':
        del q[0]['tiers'][0]['request']
    with pytest.raises(ValueError):
        routing.preview(request(), q, now=NOW)


def test_reservation_one_use_and_no_refund(tmp_path):
    ledger = routing.RoutingLedger(tmp_path / 'ledger')
    p = preview()
    result = ledger.reserve(request(), quotes(), routing.fingerprint(p), now=NOW)
    assert result['reserved_calls'] == 48 and result['scope'] == 'host-local-campaign-reservations'
    with pytest.raises(ValueError):
        ledger.reserve(request(), quotes(), routing.fingerprint(p), now=NOW)
    second = {**request(), 'campaign_id': 'e' * 64, 'calls': 4}
    with pytest.raises(ValueError):
        ledger.reserve(second, quotes(), routing.fingerprint(routing.preview(second, quotes(), now=NOW)), now=NOW)
    assert routing.RoutingLedger(tmp_path / 'ledger').summary('groq', now=NOW)['month_reserved'] == 48


def test_approval_binds_exact_quotes_and_scope(tmp_path):
    ledger = routing.RoutingLedger(tmp_path / 'ledger')
    pin = routing.fingerprint(preview())
    with pytest.raises(ValueError):
        ledger.reserve({**request(), 'scope_sha256': 'e' * 64}, quotes(), pin, now=NOW)
    q = quotes()
    q[0]['evidence_sha256'] = 'e' * 64
    with pytest.raises(ValueError):
        ledger.reserve(request(), q, pin, now=NOW)
    assert ledger.summary('groq', now=NOW)['month_reserved'] == 0


def test_concurrent_campaigns_cannot_oversubscribe(tmp_path):
    directory = tmp_path / 'ledger'
    routing.RoutingLedger(directory)

    def reserve(i):
        r = {**request(), 'campaign_id': f'{i:064x}'}
        p = routing.preview(r, quotes(), now=NOW)
        try:
            routing.RoutingLedger(directory).reserve(r, quotes(), routing.fingerprint(p), now=NOW)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(reserve, range(8))) == 1
    assert routing.RoutingLedger(directory).summary('groq', now=NOW)['month_reserved'] == 48


def test_provider_separation_and_day_month_caps(tmp_path):
    ledger = routing.RoutingLedger(tmp_path / 'ledger')
    r = request('public-edit', 12)
    ledger.reserve(r, quotes('public-edit'), routing.fingerprint(preview('public-edit', 12)), now=NOW)
    assert ledger.summary('groq', now=NOW)['day_reserved'] == 0
    assert ledger.summary('opencode', now=NOW)['day_reserved'] == 12
    r['campaign_id'] = 'f' * 64
    with pytest.raises(ValueError):
        ledger.reserve(r, quotes('public-edit'), routing.fingerprint(routing.preview(r, quotes('public-edit'), now=NOW)), now=NOW)
    assert ledger.summary('opencode', now=NOW + 86400)['day_reserved'] == 0
    assert ledger.summary('opencode', now=NOW + 86400)['month_reserved'] == 12


def test_private_directory_and_symlink_refused(tmp_path):
    path = tmp_path / 'ledger'
    path.mkdir(mode=0o755)
    with pytest.raises(ValueError):
        routing.RoutingLedger(path)
    path.chmod(0o700)
    (path / 'routing.sqlite3').symlink_to(tmp_path / 'other')
    with pytest.raises(OSError):
        routing.RoutingLedger(path)


def test_cli_preview_offline(tmp_path, capsys, monkeypatch):
    f = tmp_path / 'input.json'
    f.write_text(json.dumps({'request': request(), 'quotes': quotes()}))
    f.chmod(0o600)
    monkeypatch.setattr(routing.time, 'time', lambda: NOW)
    assert routing.main(['preview', '--input', str(f)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'REVIEW_REQUIRED'
    assert report['approve_sha256'] == routing.fingerprint(preview())


def test_gate_binds_dispatch_parameters(tmp_path):
    ledger = routing.RoutingLedger(tmp_path / 'ledger')
    row = {'request': request(), 'quotes': quotes()}
    approval = routing.fingerprint(preview())
    for purpose, scope, calls in [('public-edit', 'c' * 64, 12),
                                  ('private-issue', 'f' * 64, 12),
                                  ('private-issue', 'c' * 64, 4)]:
        with pytest.raises(ValueError):
            routing.reserve_dispatch(ledger, row, approval, purpose=purpose,
                                     scope_sha256=scope, calls=calls, now=NOW)
    assert ledger.summary('groq', now=NOW)['day_reserved'] == 0
    assert routing.reserve_dispatch(ledger, row, approval, purpose='private-issue',
                                    scope_sha256='c' * 64, calls=12, now=NOW)['status'] == 'RESERVED'


def test_all_price_tiers_and_monthly_cap(tmp_path):
    q = quotes('public-edit')
    q[0]['tiers'].append({**q[0]['tiers'][0], 'output': 0.1})
    with pytest.raises(ValueError):
        routing.preview(request('public-edit', 12), q, now=NOW)
    ledger = routing.RoutingLedger(tmp_path / 'ledger')
    for i in range(5):
        now = NOW + 86400 * i
        r = {**request('public-edit', 12), 'campaign_id': f'{i:064x}'}
        q = quotes('public-edit')
        for item in q:
            item['observed_at'], item['expires_at'] = now, now + 300
        approval = routing.fingerprint(routing.preview(r, q, now=now))
        if i == 4:
            with pytest.raises(ValueError):
                ledger.reserve(r, q, approval, now=now)
        else:
            ledger.reserve(r, q, approval, now=now)
    assert ledger.summary('opencode', now=NOW + 4 * 86400)['month_reserved'] == 48
    assert ledger.summary('opencode', now=NOW + 31 * 86400)['month_reserved'] == 0
