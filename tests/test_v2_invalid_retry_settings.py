"""Réglages de reprise invalides refusés, et écritures jamais rejouées."""
from __future__ import annotations

import json
from urllib.error import URLError

import pytest

from opencode_pipeline import v2_real_publish as publish
from opencode_pipeline.operational_limits import parse

KEYS = ('v2_real_publish.http_attempts', 'v2_real_publish.retry_delay',
        'v2_real_publish.retry_after_max_sec', 'v2_actions_node_deps.download_attempts',
        'v2_actions_node_deps.retry_delay', 'v2_native_provider.preflight_attempts',
        'v2_native_provider.preflight_retry_delay', 'v2_native_provider.command_ready_seconds')


@pytest.mark.parametrize('key', KEYS)
@pytest.mark.parametrize('value', [-1, '3', True, None, 10**12])
def test_invalid_retry_setting_is_refused(key, value):
    with pytest.raises(ValueError):
        parse(json.dumps({key: value}))


@pytest.mark.parametrize('method', ['POST', 'PUT'])
def test_write_is_not_replayed_when_the_response_is_lost(monkeypatch, method):
    """Une coupure après envoi peut masquer un succès : un seul essai."""
    api = publish.GitLab('https://gitlab.example', 'token')
    seen = []

    def lost(req, timeout):
        seen.append(req.get_method())
        raise URLError(TimeoutError())

    monkeypatch.setattr(api._opener, 'open', lost)
    with pytest.raises(ValueError, match='real-gitlab-transport'):
        api.request('projects/1/merge_requests', {'title': 't'}, method=method)
    assert seen == [method]


def test_body_without_method_is_a_single_post(monkeypatch):
    api = publish.GitLab('https://gitlab.example', 'token')
    seen = []

    def lost(req, timeout):
        seen.append(req.get_method())
        raise ConnectionResetError

    monkeypatch.setattr(api._opener, 'open', lost)
    with pytest.raises(ValueError):
        api.request('projects/1/issues/1/notes', {'body': 'x'})
    assert seen == ['POST']
