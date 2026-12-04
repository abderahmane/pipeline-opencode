import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from v2_runtime_capture import check_identity, probe_args  # noqa: E402


def sample():
    image = {'Id': 'sha256:' + 'a' * 64, 'Config': {'Labels': {
        'pipeline.v2.revision': 'rev', 'pipeline.v2.lock-sha256': 'lock'},
        'Entrypoint': ['tini', '--', 'python3', '-m', 'opencode_pipeline.opencode_v2_preflight'], 'Cmd': []}}
    base = {'Id': 'sha256:' + 'b' * 64}
    report = {'schema': 1, 'revision': 'rev', 'lock_sha256': 'lock', 'v2_image_id': image['Id'],
              'v1_image_id': base['Id'], 'configuration_smoke_passed': True,
              'configuration_smoke_exit': 0, 'production_ready': False}
    return report, image, base


def test_matching_recipe():
    check_identity(*sample(), 'rev', 'lock')


@pytest.mark.parametrize('key,value', [('revision', 'other'), ('lock_sha256', 'other'),
    ('v2_image_id', 'other'), ('v1_image_id', 'other'), ('configuration_smoke_passed', False),
    ('configuration_smoke_exit', 1), ('production_ready', True), ('schema', 2)])
def test_refuse_mismatched_recipe(key, value):
    report, image, base = sample()
    report[key] = value
    with pytest.raises(ValueError):
        check_identity(report, image, base, 'rev', 'lock')


def test_refuse_same_image():
    report, image, _ = sample()
    report['v1_image_id'] = image['Id']
    with pytest.raises(ValueError):
        check_identity(report, image, image, 'rev', 'lock')


def test_probe_is_offline_and_fixed():
    args = probe_args(sample()[1]['Id'], 'test', 'run --help')
    assert '--network=none' in args and '--read-only' in args and '--cap-drop=ALL' in args
    assert '--volume' not in args and '-v' not in args
    assert args[-2:] == ('run', '--help')
    with pytest.raises(ValueError):
        probe_args(sample()[1]['Id'], 'test', 'run arbitrary')
