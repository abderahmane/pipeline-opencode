"""V2 ECC catalogue and isolated profile contracts; never run a provider."""
import hashlib
import json
import os
import shutil
import stat
import subprocess
import textwrap
import zipfile
from pathlib import Path

import pytest

from benchmarks.qualification_readiness import content_manifest
from scripts import v2_ext_ecc_catalog as catalog


@pytest.fixture
def export(tmp_path, monkeypatch):
    # Synthetic definitions with real catalogue names; never replace the production pins.
    files = {}
    pins = catalog.pinned_sources()
    commands = catalog.names(pins, '.opencode/commands/', '.md')
    agents = catalog.names(pins, '.opencode/prompts/agents/', '.txt')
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
    monkeypatch.setattr(catalog, 'pinned_sources', lambda: {k: hashlib.sha256(b).hexdigest() for k, b in files.items()})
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
    report = catalog.inspect_export(export())
    assert report['status'] == 'SOURCE_VERIFIED_NOT_RUNTIME_QUALIFIED'
    assert len(report['commands']) == 26
    assert len(report['agents']) == 25
    assert len(report['tools']) == 8
    assert report['production_ready'] is False
    assert report['native_runtime_qualified'] is False
    profile = catalog.prepare_profile(export(), 'plan')
    assert set(profile['definitions']['commands']) == {'plan'}
    assert set(profile['definitions']['agents']) == {'planner'}
    assert profile['definitions']['agents']['planner']['permissions'][0]['effect'] == 'deny'
    assert {r['action'] for r in profile['definitions']['agents']['planner']['permissions'] if r['effect'] == 'allow'} == {'read', 'glob', 'grep'}
    assert 'plugin' not in profile['definitions']
    assert profile['launch_authorized'] is False


def test_all_commands_preparable(export):
    archive = export()
    for command in catalog.inspect_export(archive)['commands']:
        result = catalog.prepare_profile(archive, command)
        assert set(result['definitions']['commands']) == {command}
        assert result['production_ready'] is False


@pytest.mark.parametrize('entry', ['.opencode/commands/plan.md', '.opencode/plugins/ecc-hooks.ts',
                                   'scripts/lib/memory-vault.js'])
def test_modified_or_missing_sources_refused(export, entry):
    with pytest.raises(ValueError):
        catalog.inspect_export(export({entry: b'tampered'}))
    with pytest.raises(ValueError):
        catalog.inspect_export(export({entry: None}))


def test_duplicate_and_symlink_refused(export):
    archive = export()
    with zipfile.ZipFile(archive, 'a') as z, pytest.warns(UserWarning):
        z.writestr('package.json', b'{}')
    with pytest.raises(ValueError):
        catalog.inspect_export(archive)
    archive = export({'.opencode/commands/plan.md': None})
    info = zipfile.ZipInfo('.opencode/commands/plan.md')
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, 'a') as z:
        z.writestr(info, 'target')
    with pytest.raises(ValueError):
        catalog.inspect_export(archive)


def test_unknown_command_and_archive_path(export, tmp_path):
    archive = export()
    with pytest.raises(ValueError):
        catalog.prepare_profile(archive, '../plan')
    link = tmp_path / 'link.zip'
    link.symlink_to(archive)
    with pytest.raises(ValueError):
        catalog.inspect_export(link)


def test_real_inventory_without_export():
    row = catalog.inventory()
    assert len(row['commands']) == 26
    assert len(row['agents']) == 25
    assert len(row['tools']) == 8
    assert row['status'] == 'SOURCE_EXPORT_REQUIRED'
    assert row['production_ready'] is False


def test_matrix_covers_all_cases_without_claiming_execution(export):
    row = catalog.qualification_matrix(export())
    assert len(row['cases']) == 59
    assert len({(case['kind'], case['name']) for case in row['cases']}) == 59
    assert all(case['status'] == 'NOT_RUN' for case in row['cases'])
    assert row['production_ready'] is False


def test_v2_ext_workflow_is_offline_and_branch_scoped():
    path = Path(__file__).resolve().parents[1] / '.github/workflows/qualification-v2-extensions.yml'
    text = path.read_text()
    assert "    branches: [opencode-v2]\n" in text
    assert "permissions:\n  contents: read\n" in text
    assert "    if: github.ref_name == 'opencode-v2'\n" in text
    assert 'secrets.' not in text
    assert 'scripts.v2_ci_regression' in text
    assert ' --release-tags' in text


def test_v2_ext_workflow_installs_typescript_outside_reviewed_sources(tmp_path):
    """Run the CI shell block with a synthetic npm that creates a real symlink."""
    root = Path(__file__).resolve().parents[1]
    workflow = (root / '.github/workflows/qualification-v2-extensions.yml').read_text()
    source = tmp_path / 'v2-reviewed'
    manifests = source / 'scripts/v2_qualification_tools'
    manifests.mkdir(parents=True)
    for name in ('package.json', 'package-lock.json'):
        shutil.copyfile(root / 'scripts/v2_qualification_tools' / name, manifests / name)
    before = content_manifest(source)
    runner_temp = tmp_path / 'runner-temp'
    runner_temp.mkdir()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    npm = bin_dir / 'npm'
    npm.write_text("""#!/bin/sh
set -eu
test "$#" -eq 6
test "$1" = ci
test "$2" = --prefix
test "$4" = --ignore-scripts
test "$5" = --no-audit
test "$6" = --no-fund
test -f "$3/package.json"
test -f "$3/package-lock.json"
mkdir -p "$3/node_modules/.bin" "$3/node_modules/typescript/lib"
printf 'fixture' > "$3/node_modules/typescript/lib/typescript.js"
ln -s ../typescript/lib/typescript.js "$3/node_modules/.bin/tsc"
""")
    npm.chmod(0o700)
    step = workflow.split('      - name: TypeScript verrouillé', 1)[1]
    step = step.split('      - name: Contrôles statiques', 1)[0]
    shell = textwrap.dedent(step.split('        run: |\n', 1)[1])
    subprocess.run(['bash', '-e', '-o', 'pipefail', '-c', shell], cwd=source,
                   env={'PATH': str(bin_dir) + os.pathsep + os.defpath,
                        'RUNNER_TEMP': str(runner_temp)}, check=True, timeout=15)
    tools = runner_temp / 'v2-qualification-tools'
    for name in ('package.json', 'package-lock.json'):
        assert (tools / name).read_bytes() == (manifests / name).read_bytes()
    assert (tools / 'node_modules/.bin/tsc').is_symlink()
    assert (tools / 'node_modules/typescript/lib/typescript.js').is_file()
    assert 'V2_TEST_TYPESCRIPT: ${{ runner.temp }}/v2-qualification-tools/node_modules/typescript/lib/typescript.js' in workflow
    assert content_manifest(source) == before
    # The original security restriction still rejects links inside the tree.
    (source / 'unexpected-link').symlink_to(tools)
    with pytest.raises(ValueError, match='Symbolic links'):
        content_manifest(source)
