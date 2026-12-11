import json
import zipfile
from pathlib import Path

import pytest

from benchmarks.integration_readiness import ANCHORS, inventory, report, source_inputs


def test_missing_sources_are_blocking(tmp_path):
    r = report(tmp_path)
    assert r['schema'] == 2
    assert 'lot12' not in r and 'lot13' not in r
    assert r['v2_l12']['state'] == 'blocked_missing_sources'
    assert len(r['v2_l12']['missing']) == 2
    assert not r['v2_l12']['contract_verified'] and not r['v2_l13']['concurrency_enabled']
    assert not r['production_ready']


def test_artifacts_never_unlock(tmp_path):
    pa = tmp_path / 'pa.zip'
    with zipfile.ZipFile(pa, 'w') as z:
        z.writestr('README', 'synthetic')
    w = tmp_path / 'n8n.json'
    w.write_text(json.dumps({'nodes': [{'parameters': {'secret': 'DO_NOT_REPORT'}}], 'connections': {}}))
    r = report(tmp_path, pa, [w])
    assert r['v2_l12']['state'] == 'manual_source_review_required'
    assert len(r['v2_l12']['artifacts']) == 2
    assert r['v2_l12']['artifacts'][1]['node_count'] == 1
    assert 'DO_NOT_REPORT' not in json.dumps(r)
    assert not r['v2_l12']['contract_verified'] and not r['v2_l13']['concurrency_enabled']


def test_invalid_export(tmp_path):
    w = tmp_path / 'n8n.json'
    w.write_text('{}')
    with pytest.raises(ValueError):
        source_inputs(None, [w])


def test_non_zip(tmp_path):
    pa = tmp_path / 'pa.zip'
    pa.write_text('not zip')
    with pytest.raises(ValueError):
        source_inputs(pa, [])


def test_duplicate_workflow(tmp_path):
    w = tmp_path / 'n8n.json'
    w.write_text('{"nodes": [], "connections": {}}')
    with pytest.raises(ValueError):
        source_inputs(None, [w, w])


def test_symlink_refused(tmp_path):
    w = tmp_path / 'n8n.json'
    w.write_text('{"nodes": [], "connections": {}}')
    link = tmp_path / 'link.json'
    link.symlink_to(w)
    with pytest.raises(ValueError):
        source_inputs(None, [link])


def test_inventory_actual_repository():
    repo = Path(__file__).resolve().parents[1]
    r = inventory(repo)
    assert {x['path'] for x in r} == set(ANCHORS)
    assert all(x.get('sha256') for x in r)
    assert all(all(matches for matches in x['anchors'].values()) for x in r)
