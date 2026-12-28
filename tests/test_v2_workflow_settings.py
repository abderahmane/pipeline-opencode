"""Variables de qualification : anciennes reprises ou refusées, jamais ignorées."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import v2_workflow_settings as settings

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/qualification-v2-extensions.yml').read_text()
DEFAULTS = {'DEFAULT_' + suffix: value
            for suffix, value in re.findall(r"DEFAULT_([A-Z_]+): '([0-9]+)'", WORKFLOW)}
SUFFIXES = [suffix for suffix, _ in settings.SETTINGS.values()]


def test_defaults_are_unchanged():
    assert settings.resolve(DEFAULTS) == {
        'offline_timeout_minutes': 30, 'native_timeout_minutes': 240,
        'consolidated_timeout_minutes': 10, 'retention_days': 7}


@pytest.mark.parametrize('output,suffix', [(o, s) for o, (s, _) in settings.SETTINGS.items()])
def test_old_new_conflict_and_reject(output, suffix, capsys):
    new, old = 'QUALIFICATION_V2_' + suffix, 'QUALIFICATION_V3_' + suffix
    assert settings.resolve(DEFAULTS | {old: '3', new: ''})[output] == 3
    assert f'::warning::{old}' in capsys.readouterr().out
    assert settings.resolve(DEFAULTS | {new: '4'})[output] == 4
    assert settings.resolve(DEFAULTS | {new: '5', old: '5'})[output] == 5
    with pytest.raises(ValueError, match='legacy-setting-conflict'):
        settings.resolve(DEFAULTS | {new: '5', old: '6'})
    with pytest.raises(ValueError, match='legacy-setting-rejected'):
        settings.resolve(DEFAULTS | {old: '3', 'V2_LEGACY_CONFIG': 'reject'})


@pytest.mark.parametrize('suffix', SUFFIXES)
@pytest.mark.parametrize('bad', ['0', '-1', '1.5', 'abc', '1e3', '999999', '\u0663'])
def test_invalid_values_are_refused_under_either_name(suffix, bad):
    for name in ('QUALIFICATION_V2_' + suffix, 'QUALIFICATION_V3_' + suffix):
        with pytest.raises(ValueError, match='invalid-qualification-setting'):
            settings.resolve(DEFAULTS | {name: bad})


def test_invalid_policy_is_refused_even_without_old_names():
    with pytest.raises(ValueError, match='invalid-v2-legacy-config'):
        settings.resolve(DEFAULTS | {'V2_LEGACY_CONFIG': 'maybe'})


@pytest.mark.parametrize('extra,code,expected', [
    ({'QUALIFICATION_V3_NATIVE_ECC_TIMEOUT_MINUTES': '90'}, 0, 'native_timeout_minutes=90\n'),
    ({'QUALIFICATION_V3_NATIVE_ECC_TIMEOUT_MINUTES': '90', 'V2_LEGACY_CONFIG': 'reject'}, 1, ''),
])
def test_command_writes_outputs_only_on_success(tmp_path, extra, code, expected):
    output = tmp_path / 'out'
    output.write_text('')
    env = {'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(output)} | DEFAULTS | extra
    result = subprocess.run([sys.executable, '-m', 'scripts.v2_workflow_settings'], cwd=ROOT,
                            env=env, capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == code, result.stderr
    assert expected in output.read_text() and (bool(expected) == bool(output.read_text()))


def test_workflow_resolves_before_every_job_limit():
    assert 'fromJSON(vars.' not in WORKFLOW
    for suffix in SUFFIXES:
        for prefix in ('QUALIFICATION_V2_', 'QUALIFICATION_V3_'):
            assert f'{prefix}{suffix}: ${{{{ vars.{prefix}{suffix} }}}}' in WORKFLOW
    for output in settings.SETTINGS:
        assert f'{output}: ${{{{ steps.resolve.outputs.{output} }}}}' in WORKFLOW
        assert f'fromJSON(needs.settings.outputs.{output})' in WORKFLOW
    # Chaque job qui lit une sortie dépend directement du job settings.
    for block in re.split(r'\n  (?=[a-z-]+:\n)', WORKFLOW.split('\njobs:\n')[1])[1:]:
        if 'needs.settings.' in block:
            assert re.search(r'^    needs: (\[settings, .*\]|settings)$', block, re.M), block[:40]
