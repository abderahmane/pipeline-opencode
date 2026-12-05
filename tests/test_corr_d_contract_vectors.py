"""Canonical shared PA annotation vectors; mirrored in Project Architect."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from opencode_pipeline.admission import AdmissionError, parse_annotation

VECTORS = json.loads((Path(__file__).parent / 'fixtures/pa_contract_v2_vectors.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('row', VECTORS['vectors'], ids=lambda row: row['name'])
def test_shared_annotation_vector(row):
    assert VECTORS['schema'] == 'pa-annotation-v2-vectors/1'
    if row['valid']:
        assert parse_annotation(row).contract == 2
    else:
        with pytest.raises(AdmissionError):
            parse_annotation(row)
