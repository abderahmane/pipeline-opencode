import argparse
from datetime import UTC, datetime

import pytest

from scripts import v2_ext_routed_issue as routed
from scripts import v2_ext_routing as routing

NOW = int(datetime(2026, 12, 15, 12, tzinfo=UTC).timestamp())


def arguments(tmp_path):
    request = {'purpose': 'private-issue', 'campaign_id': 'a' * 64,
               'account_sha256': 'b' * 64, 'scope_sha256': 'c' * 64, 'calls': 12,
               'confirm_free_only': True, 'authorize_external_processing': True}
    quotes = [{'model': model, 'account_sha256': 'b' * 64, 'observed_at': NOW,
               'expires_at': NOW + 300, 'evidence_sha256': 'd' * 64,
               'tiers': [{'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0,
                          'request': 0}]} for model in routing.models_for('private-issue')]
    row = {'request': request, 'quotes': quotes}
    args = argparse.Namespace(command='run', approve='c' * 64, calls=12,
                              confirm_free_only=True, authorize_external_processing=True,
                              exclusive_gateway=True, routing_ledger=tmp_path / 'ledger',
                              routing_approve=routing.fingerprint(routing.preview(request, quotes, now=NOW)))
    return args, row


def test_reserve_before_dispatch_and_refuse_replay(tmp_path, monkeypatch):
    args, row = arguments(tmp_path)
    monkeypatch.setattr(routed.sys, 'platform', 'linux')
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    seen = []

    def dispatch(a, env, token, password):
        seen.append(a.approve)
        assert routing.RoutingLedger(args.routing_ledger).summary('groq', now=NOW)['day_reserved'] == 48
        return {'status': 'PASS', 'production_ready': False, 'free_proven': False, 'published': False}

    result = routed.run(args, row, {}, 'test-token', 'test-password', now=NOW, dispatch=dispatch)
    assert result['status'] == 'PASS' and result['routing']['reserved_calls'] == 48
    assert result['production_ready'] is False and result['free_proven'] is False
    with pytest.raises(ValueError):
        routed.run(args, row, {}, 'test-token', 'test-password', now=NOW, dispatch=dispatch)
    assert seen == ['c' * 64]


def test_failed_dispatch_keeps_budget(tmp_path, monkeypatch):
    args, row = arguments(tmp_path)
    monkeypatch.setattr(routed.sys, 'platform', 'linux')
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)

    def dispatch(*_args):
        raise RuntimeError('network-uncertain')

    with pytest.raises(RuntimeError):
        routed.run(args, row, {}, 'test-token', 'test-password', now=NOW, dispatch=dispatch)
    assert routing.RoutingLedger(args.routing_ledger).summary('groq', now=NOW)['day_reserved'] == 48


@pytest.mark.parametrize('change', [{'approve': 'f' * 64}, {'calls': 4}, {'command': 'publish-draft'},
                                    {'confirm_free_only': False}, {'exclusive_gateway': False},
                                    {'authorize_external_processing': False}])
def test_refuse_wrong_scope_or_action(tmp_path, monkeypatch, change):
    args, row = arguments(tmp_path)
    monkeypatch.setattr(routed.sys, 'platform', 'linux')
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    for k, v in change.items():
        setattr(args, k, v)
    with pytest.raises(ValueError):
        routed.run(args, row, {}, 'test-token', 'test-password', now=NOW,
                   dispatch=lambda *_args: pytest.fail('unexpected dispatch'))


def test_refuse_hosted_runner(tmp_path, monkeypatch):
    args, row = arguments(tmp_path)
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    with pytest.raises(ValueError):
        routed.run(args, row, {}, 'test-token', 'test-password', now=NOW,
                   dispatch=lambda *_args: pytest.fail('unexpected dispatch'))
