import argparse
import json
from pathlib import Path

import pytest

from scripts import v2_ext_direct as direct


def test_profile_is_fixed_native_and_deny_by_default():
    profile = direct.profile()
    assert profile['model'] == 'opencode/big-pickle'
    assert profile['provider'] == 'opencode'
    assert profile['base_url'] == 'https://opencode.ai/inference/openai/v1'
    assert profile['version'] == '2.3.0'
    assert profile['external_gateway'] is False
    assert profile['production_ready'] is False
    assert profile['free_proven'] is False
    assert profile['auth'] == 'private-api-key-file'


def test_image_identity_and_offline_probe():
    image = 'sha256:' + 'a' * 64
    args = direct.image_probe_args(image)
    assert args[args.index('--network') + 1] == 'none'
    assert args[args.index('--pull') + 1] == 'never'
    assert args[args.index('--user') + 1] == '1000:1000'
    assert '--read-only' in args and '--mount' not in args and '-v' not in args
    assert direct.BINARY_SHA in args[-1]
    assert 'opencode v2.3.0' in args[-1]
    with pytest.raises(ValueError):
        direct.image_probe_args('opencode:latest')


def test_probe_requires_exact_image_and_success():
    image = 'sha256:' + 'a' * 64

    class Docker:
        def image(self, value):
            assert value == image

        def command(self, *args, **kwargs):
            assert args == tuple(direct.image_probe_args(image))
            return b'V2_VERSION_PIN_OK\n'

    assert direct.check_image(Docker(), image)['status'] == 'PIN_VERIFIED'

    class Wrong(Docker):
        def command(self, *args, **kwargs):
            return b'wrong\n'

    with pytest.raises(ValueError):
        direct.check_image(Wrong(), image)


def arguments(tmp_path):
    source = tmp_path / 'project'
    source.mkdir()
    task = tmp_path / 'task.txt'
    task.write_text('Public fixture')
    key = tmp_path / 'key'
    key.write_text('secret-test-value')
    key.chmod(0o600)
    return argparse.Namespace(source=source, out=tmp_path / 'out', key_file=key, task_file=task,
                              lock=tmp_path / 'lock', seccomp=tmp_path / 'seccomp', scanner=tmp_path / 'scanner',
                              scanner_sha256='a' * 64, commit='b' * 40, egress_network='trusted-egress',
                              allow=['src.py'], max_calls=6, seconds=180, timeout=120, proxy_image='sha256:' + 'a' * 64,
                              authorize_public_code=True)


def test_direct_invokes_native_controller_only_and_never_publishes(tmp_path):
    a = arguments(tmp_path)
    image = 'sha256:' + 'a' * 64
    observed = []

    def flow(*args, **kwargs):
        cfg = kwargs['provider_config']
        assert cfg.stat().st_mode & 0o777 == 0o600
        assert json.loads(cfg.read_text()) == {'provider': 'opencode', 'base_url': direct.BASE_URL,
                                               'proxy_image': image}
        assert kwargs['key_file'] == a.key_file
        assert kwargs['model'] == 'opencode/big-pickle'
        assert kwargs['runtime_unqualified'] is True
        assert kwargs['authorized'] is True
        assert kwargs['max_corrections'] == 0
        assert kwargs['max_calls'] == 6
        assert kwargs['phase_options'] == {'ecc_enabled': False}
        observed.append(cfg)
        return {'status': 'PASS', 'published': False, 'production_ready': False, 'provider_transport': 'native-opencode', 'private': 'do-not-display'}

    report = direct.run_candidate(a, flow=flow, inspect_runtime=lambda _: (image, image))
    assert report['status'] == 'LOCAL_CANDIDATE_PASS'
    assert not report['production_ready'] and not report['free_proven'] and not report['published']
    assert 'do-not-display' not in json.dumps(report)
    assert not observed[0].exists()


@pytest.mark.parametrize('field,value', [('authorize_public_code', False), ('max_calls', 0), ('max_calls', 13),
                                        ('seconds', 0), ('seconds', 601), ('commit', 'HEAD'),
                                        ('allow', []), ('scanner_sha256', 'bad'), ('proxy_image', 'latest'), ('timeout', 301)])
def test_refuses_invalid_inputs_before_runtime(tmp_path, field, value):
    a = arguments(tmp_path)
    setattr(a, field, value)
    with pytest.raises(ValueError):
        direct.run_candidate(a, flow=lambda *args, **kwargs: pytest.fail('flow'),
                             inspect_runtime=lambda _: pytest.fail('runtime'))


def test_refuses_credentials_inside_source_or_public_mode(tmp_path):
    a = arguments(tmp_path)
    a.key_file = a.source / 'key'
    a.key_file.write_text('test')
    a.key_file.chmod(0o600)
    with pytest.raises(ValueError):
        direct.run_candidate(a, flow=lambda *args, **kwargs: pytest.fail('flow'),
                             inspect_runtime=lambda _: pytest.fail('runtime'))
    a.key_file = tmp_path / 'key'
    a.key_file.chmod(0o644)
    with pytest.raises(ValueError):
        direct.run_candidate(a, flow=lambda *args, **kwargs: pytest.fail('flow'),
                             inspect_runtime=lambda _: pytest.fail('runtime'))


def test_refuses_unexpected_publication_or_admission(tmp_path):
    a = arguments(tmp_path)
    image = 'sha256:' + 'a' * 64
    for result in ({'status': 'PASS', 'published': True}, {'status': 'PASS', 'production_ready': True}):
        with pytest.raises(ValueError):
            direct.run_candidate(a, flow=lambda *args, result=result, **kwargs: result,
                                 inspect_runtime=lambda _: (image, image))


def test_candidate_dockerfile_is_isolated():
    content = (Path(__file__).resolve().parents[1] / 'docker/v2-extensions/Dockerfile').read_text()
    assert 'ARG BASE_IMAGE' in content and 'FROM ${BASE_IMAGE}' in content
    assert 'opencode v2.3.0' in content and direct.BINARY_SHA in content
    assert 'production-ready="false"' in content
    assert 'USER 1000:1000' in content and 'CMD ["--version"]' in content
    assert 'npm install' not in content and 'COPY' not in content


def test_real_runtime_manifest_has_no_proxy_role(tmp_path, monkeypatch):
    a = arguments(tmp_path)
    agent = 'sha256:' + 'b' * 64
    images = {role: {'image_id': agent} for role in ('agent', 'helper', 'test', 'gateway')}
    monkeypatch.setattr(direct, 'load_runtime_manifest', lambda *args: {'images': images})
    seen = []

    class Docker:
        def image(self, value):
            seen.append(value)

        def command(self, *args, **kwargs):
            return b'V2_VERSION_PIN_OK\n'

    monkeypatch.setattr(direct, 'Docker', Docker)
    assert direct.runtime(a) == (agent, a.proxy_image)
    assert seen == [a.proxy_image, agent]


def test_unexpected_native_transport_refused(tmp_path):
    a = arguments(tmp_path)
    image = a.proxy_image
    with pytest.raises(ValueError, match='v2-unexpected-provider-transport'):
        direct.run_candidate(a, flow=lambda *args, **kwargs: {'status': 'PASS', 'published': False,
                              'production_ready': False, 'provider_transport': 'gateway'},
                             inspect_runtime=lambda _: (image, image))


def test_routed_direct_reserves_before_native_flow(tmp_path):
    from scripts import v2_ext_routing as routing

    a = arguments(tmp_path)
    now = 1797336000
    scope = direct.routing_scope(a, a.task_file.read_text())
    request = {'purpose': 'public-edit', 'campaign_id': 'a' * 64,
               'account_sha256': 'b' * 64, 'scope_sha256': scope, 'calls': a.max_calls,
               'confirm_free_only': True, 'authorize_external_processing': True}
    quotes = [{'model': direct.MODEL, 'account_sha256': 'b' * 64, 'observed_at': now,
               'expires_at': now + 300, 'evidence_sha256': 'd' * 64,
               'tiers': [{'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0, 'request': 0}]}]
    row = {'request': request, 'quotes': quotes}
    approve = routing.fingerprint(routing.preview(request, quotes, now=now))
    ledger = routing.RoutingLedger(tmp_path / 'ledger')

    def flow(*args, **kwargs):
        assert ledger.summary('opencode', now=now)['day_reserved'] == 6
        return {'status': 'PASS', 'published': False, 'production_ready': False,
                'provider_transport': 'native-opencode'}

    a.task_file.write_text('Changed task')
    with pytest.raises(ValueError, match='dispatch-binding'):
        direct.run_routed_candidate(a, ledger, row, approve, now=now, flow=flow,
                                    inspect_runtime=lambda _: (a.proxy_image, a.proxy_image))
    assert ledger.summary('opencode', now=now)['day_reserved'] == 0
    a.task_file.write_text('Public fixture')
    result = direct.run_routed_candidate(a, ledger, row, approve, now=now, flow=flow,
                                        inspect_runtime=lambda _: (a.proxy_image, a.proxy_image))
    assert result['routing']['reserved_calls'] == 6
    assert result['status'] == 'LOCAL_CANDIDATE_PASS'
    with pytest.raises(ValueError):
        direct.run_routed_candidate(a, ledger, row, approve, now=now, flow=flow,
                                    inspect_runtime=lambda _: (a.proxy_image, a.proxy_image))
