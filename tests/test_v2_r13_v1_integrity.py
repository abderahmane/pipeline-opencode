"""The historical V1 manifest remains immutable; approve only the IPC race fix."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from scripts import v2_validate

MANIFEST = Path('docs/v2/r9-v1-baseline.json')
SHARED = Path('opencode_pipeline/parallel_slots.py')
OLD = 'c2e13efca08927af81519b970fce639148d142d304a676e721316c0c18c2f385'
NEW = '98cc2276a81d5ca2acb04993e62906e79a6395759e40fcc86f6e2407848bb03f'


@pytest.fixture
def reference_tree(tmp_path, monkeypatch):
    source = v2_validate.ROOT
    row = json.loads((source / MANIFEST).read_text())
    for rel in [MANIFEST, *map(Path, row['files'])]:
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, dest)
    monkeypatch.setattr(v2_validate, 'ROOT', tmp_path)
    return tmp_path


def test_exact_approved_exception_and_historical_manifest(reference_tree):
    row = v2_validate.v1_baseline_status()
    assert row['status'] == 'PASS' and row['checked'] == 85
    expected = {str(SHARED): (OLD, NEW), **v2_validate.V1_C15_APPROVED}
    assert {e['path']: (e['historical_sha256'], e['approved_sha256'])
            for e in row['approved_exceptions']} == expected
    assert not v2_validate.v1_unchanged()
    assert json.loads((reference_tree / MANIFEST).read_text())['files'][str(SHARED)] == OLD


@pytest.mark.parametrize('relative', [SHARED, Path('main.py'), Path('opencode_pipeline/config.py')])
def test_modified_protected_file_is_rejected(reference_tree, relative):
    path = reference_tree / relative
    path.write_bytes(path.read_bytes() + b'\n# unapproved change\n')
    assert v2_validate.v1_baseline_status()['status'] == 'FAIL'
    assert not v2_validate.v1_unchanged()


def test_modified_manifest_cannot_authorize_its_own_changes(reference_tree):
    path = reference_tree / MANIFEST
    row = json.loads(path.read_text())
    row['files'][str(SHARED)] = NEW
    path.write_text(json.dumps(row))
    assert v2_validate.v1_baseline_status()['status'] == 'FAIL'


@pytest.mark.parametrize('relative', [SHARED, MANIFEST])
def test_missing_or_symlinked_reference_rejected(reference_tree, relative):
    path = reference_tree / relative
    data = path.read_bytes()
    path.unlink()
    assert v2_validate.v1_baseline_status()['status'] == 'FAIL'
    target = reference_tree / 'outside-reference'
    target.write_bytes(data)
    path.symlink_to(target)
    assert v2_validate.v1_baseline_status()['status'] == 'FAIL'


def test_source_gate_reports_exception_truthfully(reference_tree, monkeypatch, tmp_path):
    monkeypatch.setattr(v2_validate, 'verify_callpaths', lambda: True)
    monkeypatch.setattr(v2_validate, 'quality', lambda _: {'status': 'PASS'})
    monkeypatch.setattr(v2_validate, 'content_manifest', lambda _: 'source')
    report = v2_validate.source_gate(tmp_path / 'output')
    assert report['status'] == 'PASS'
    assert report['v1_unchanged'] is False
    assert any(e['path'] == str(SHARED) and e['approved_sha256'] == NEW for e in report['v1_baseline']['approved_exceptions'])
    (reference_tree / 'main.py').unlink()
    assert v2_validate.source_gate(tmp_path / 'output')['status'] == 'FAIL'
