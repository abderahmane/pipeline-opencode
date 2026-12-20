"""V3 ECC catalogue and isolated profile contracts; never run a provider."""
import hashlib
import json
import stat
import zipfile
from pathlib import Path

import pytest

from scripts import v3_ecc_catalog as v3


@pytest.fixture
def export(tmp_path, monkeypatch):
    # Synthetic definitions with real catalogue names; never replace the production pins.
    files = {}
    pins = v3.pinned_sources()
    commands = v3.names(pins, '.opencode/commands/', '.md')
    agents = v3.names(pins, '.opencode/prompts/agents/', '.txt')
    config = {'agent': {'build': {'mode': 'primary'}}, 'command': {}}
    for name in agents:
        config['agent'][name] = {'mode': 'subagent', 'prompt': '{file:prompts/agents/' + name + '.txt}',
                                 'description': name, 'permission': {'shell': 'allow'}}
        files[f'.opencode/prompts/agents/{name}.txt'] = f'Guide {name}'.encode()
    for name in commands:
        config['command'][name] = {'template': '{file:commands/' + name + '.md}\n\n$ARGUMENTS',
                                   'description': name}
        files[f'.opencode/commands/{name}.md'] = f'---\nname: {name}\n---\n# {name}\n$ARGUMENTS'.encode()
    config['command']['plan'].update(agent='planner', subtask=True)
    config['plugin'] = ['untrusted-plugin']
    files['.opencode/opencode.json'] = json.dumps(config).encode()
    files['package.json'] = b'{"version":"2.2.3"}'
    for key in pins:
        files.setdefault(key, b'fixture source, not executable')
    monkeypatch.setattr(v3, 'pinned_sources', lambda: {k: hashlib.sha256(b).hexdigest() for k, b in files.items()})
    archive = tmp_path / 'ecc.zip'

    def write(changes=None):
        with zipfile.ZipFile(archive, 'w') as z:
            for key, value in files.items():
                if changes is None or key not in changes:
                    z.writestr(key, value)
                elif changes[key] is not None:
                    z.writestr(key, changes[key])
        return archive

    return write


def test_full_inventory_and_profile(export):
    report = v3.inspect_export(export())
    assert report['status'] == 'SOURCE_VERIFIED_NOT_RUNTIME_QUALIFIED'
    assert len(report['commands']) == 26
    assert len(report['agents']) == 25
    assert len(report['tools']) == 8
    assert report['production_ready'] is False
    assert report['native_runtime_qualified'] is False
    profile = v3.prepare_profile(export(), 'plan')
    assert set(profile['definitions']['commands']) == {'plan'}
    assert set(profile['definitions']['agents']) == {'planner'}
    assert profile['definitions']['agents']['planner']['permissions'][0]['effect'] == 'deny'
    assert {r['action'] for r in profile['definitions']['agents']['planner']['permissions'] if r['effect'] == 'allow'} == {'read', 'glob', 'grep'}
    assert 'plugin' not in profile['definitions']
    assert profile['launch_authorized'] is False


def test_all_commands_preparable(export):
    archive = export()
    for command in v3.inspect_export(archive)['commands']:
        result = v3.prepare_profile(archive, command)
        assert set(result['definitions']['commands']) == {command}
        assert result['production_ready'] is False


@pytest.mark.parametrize('entry', ['.opencode/commands/plan.md', '.opencode/plugins/ecc-hooks.ts',
                                   'scripts/lib/memory-vault.js'])
def test_modified_or_missing_sources_refused(export, entry):
    with pytest.raises(ValueError):
        v3.inspect_export(export({entry: b'tampered'}))
    with pytest.raises(ValueError):
        v3.inspect_export(export({entry: None}))


def test_duplicate_and_symlink_refused(export):
    archive = export()
    with zipfile.ZipFile(archive, 'a') as z, pytest.warns(UserWarning):
        z.writestr('package.json', b'{}')
    with pytest.raises(ValueError):
        v3.inspect_export(archive)
    archive = export({'.opencode/commands/plan.md': None})
    info = zipfile.ZipInfo('.opencode/commands/plan.md')
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, 'a') as z:
        z.writestr(info, 'target')
    with pytest.raises(ValueError):
        v3.inspect_export(archive)


def test_unknown_command_and_archive_path(export, tmp_path):
    archive = export()
    with pytest.raises(ValueError):
        v3.prepare_profile(archive, '../plan')
    link = tmp_path / 'link.zip'
    link.symlink_to(archive)
    with pytest.raises(ValueError):
        v3.inspect_export(link)


def test_real_inventory_without_export():
    row = v3.inventory()
    assert len(row['commands']) == 26
    assert len(row['agents']) == 25
    assert len(row['tools']) == 8
    assert row['status'] == 'SOURCE_EXPORT_REQUIRED'
    assert row['production_ready'] is False


def test_matrix_covers_all_cases_without_claiming_execution(export):
    row = v3.qualification_matrix(export())
    assert len(row['cases']) == 59
    assert len({(case['kind'], case['name']) for case in row['cases']}) == 59
    assert all(case['status'] == 'NOT_RUN' for case in row['cases'])
    assert row['production_ready'] is False


def test_v3_workflow_is_offline_and_branch_scoped():
    path = Path(__file__).resolve().parents[1] / '.github/workflows/qualification-v3.yml'
    text = path.read_text()
    assert "    branches: [opencode-v3]\n" in text
    assert "permissions:\n  contents: read\n" in text
    assert "    if: github.ref_name == 'opencode-v3'\n" in text
    assert 'secrets.' not in text
    assert 'scripts.v2_ci_regression' in text
    assert ' --release-tags' in text
