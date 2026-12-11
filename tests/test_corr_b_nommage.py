"""CORR-B: distinguish the V2 roadmap from the historical repository lots."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import safe_git, v2_runtime_capture

ROOT = Path(__file__).resolve().parents[1]
OLD_LABEL = re.compile(r'\b[Ll]ots? (9|1[0-6])\b')


def _naming_violations(directory: Path) -> list[str]:
    violations = []
    for path in sorted(directory.rglob('*')):
        if path.name.startswith(('README_LOTS', 'ADR_LOT')):
            violations.append(f'obsolete filename: {path.name}')
        if path.is_file() and path.suffix in {'.py', '.md', '.json'}:
            if OLD_LABEL.search(path.read_text(encoding='utf-8')):
                violations.append(f'obsolete roadmap label: {path.name}')
    readme = directory / 'README.md'
    if not readme.is_file():
        return [*violations, 'missing README.md index']
    lines = readme.read_text(encoding='utf-8').splitlines()
    for tool in sorted(directory.glob('*.py')):
        if tool.name == '__init__.py':
            continue
        if not any(line.startswith(f'| `{tool.stem}` |') and "n'est pas" in line for line in lines):
            violations.append(f'missing explicit index entry: {tool.stem}')
    return violations


def test_roadmap_naming_and_complete_index():
    assert _naming_violations(ROOT / 'benchmarks') == []


def test_guard_negative_synthetic_directory(tmp_path):
    (tmp_path / '__init__.py').touch()
    (tmp_path / 'example.py').write_text('"""V2-L10 prototype."""\n')
    readme = tmp_path / 'README.md'
    readme.write_text("| `example` | Prototype | Ce n'est pas un benchmark. |\n")
    assert _naming_violations(tmp_path) == []

    obsolete = tmp_path / 'ADR_LOT15.md'
    obsolete.write_text('# Lot 15\n')
    assert 'obsolete filename: ADR_LOT15.md' in _naming_violations(tmp_path)
    assert 'obsolete roadmap label: ADR_LOT15.md' in _naming_violations(tmp_path)
    obsolete.unlink()

    output = tmp_path / 'result.json'
    output.write_text('{"warning":"lots 12 are pending"}')
    assert 'obsolete roadmap label: result.json' in _naming_violations(tmp_path)
    output.unlink()

    new_tool = tmp_path / 'new_tool.py'
    new_tool.touch()
    assert 'missing explicit index entry: new_tool' in _naming_violations(tmp_path)
    new_tool.unlink()
    readme.write_text('| `example` | Prototype | Benchmark. |\n')
    assert 'missing explicit index entry: example' in _naming_violations(tmp_path)


def test_metadata_limit_message_on_real_repository(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    assert safe_git.MAX_GIT_METADATA_ENTRIES == 100_000
    monkeypatch.setattr(safe_git, 'MAX_GIT_METADATA_ENTRIES', 1)
    with pytest.raises(safe_git.GitUnavailable) as exc:
        safe_git.read_git(repo, 'rev-parse', 'HEAD')
    message = str(exc.value)
    assert 'limit 1 entries exceeded' in message
    assert '2 entries seen' in message
    assert 'git gc on a dedicated reviewed recipe clone' in message


def test_capture_recognizes_archive_exception_subclass(tmp_path, monkeypatch, capsys):
    class SpecializedArchive(safe_git.ArchiveWithoutGit):
        pass

    def unavailable(*args):
        raise SpecializedArchive('synthetic archive')

    output = tmp_path / 'capture.json'
    monkeypatch.setattr(v2_runtime_capture, 'command', unavailable)
    monkeypatch.setattr(sys, 'argv', [
        'v2_runtime_capture', '--image', 'v2', '--base', 'v1',
        '--recipe', str(tmp_path / 'recipe.json'), '--out', str(output),
    ])
    assert v2_runtime_capture.main() == 1
    assert 'No .git: clone or initialize a clean reviewed checkout' in capsys.readouterr().err
    report = json.loads(output.read_text())
    assert report['complete'] is False
    assert report['production_ready'] is False
    assert report['failure_type'] == 'SpecializedArchive'
