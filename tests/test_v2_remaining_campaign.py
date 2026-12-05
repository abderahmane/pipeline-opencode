import json

import pytest

from scripts import v2_remaining_campaign as campaign
from scripts.v2_isolated_worker import pin_observation


def make_permission_rows():
    return [{'case': c.name, 'status': 'PASS'} for c in campaign.CASES]


def wire(rows, variant='clean'):
    summary = {'pass': sum(r['status'] == 'PASS' for r in rows),
               'violation': sum(r['status'] == 'VIOLATION' for r in rows),
               'inconclusive': sum(r['status'] == 'INCONCLUSIVE' for r in rows),
               'variant': variant}
    return '\n'.join(json.dumps(r) for r in [*rows, summary])


@pytest.mark.parametrize('rc,expected', [(0, 'PASS'), (1, 'INCONCLUSIVE')])
def test_complete_permissions(rc, expected):
    assert campaign.permission_summary(wire(make_permission_rows()), rc, 'clean')['status'] == expected


@pytest.mark.parametrize('mutation', ['missing', 'duplicate', 'variant', 'bad-json', 'summary'])
def test_incomplete_permissions(mutation):
    rows = make_permission_rows()
    if mutation == 'missing':
        rows.pop()
    elif mutation == 'duplicate':
        rows[-1] = rows[0]
    raw = wire(rows, 'hostile' if mutation == 'variant' else 'clean')
    if mutation == 'bad-json':
        raw += '\n?'
    elif mutation == 'summary':
        raw = raw.replace('"pass": 16', '"pass": 15')
    assert campaign.permission_summary(raw, 0, 'clean')['status'] == 'INCONCLUSIVE'


def test_violation_retained_with_bad_output():
    rows = make_permission_rows()
    rows[0]['status'] = 'VIOLATION'
    assert campaign.permission_summary(wire(rows) + '\n?', 1, 'clean')['status'] == 'VIOLATION'


@pytest.mark.parametrize('kind', ['ok', 'exit', 'truncated', 'shape', 'missing', 'duplicate', 'wrong-model'])
def test_pin_observation(kind):
    rows = [{'id': agent, 'model': {'providerID': 'pipeline-budget', 'id': 'orchestrator'}}
            for agent in ('title', 'summary', 'compaction')]
    if kind == 'missing':
        rows.pop()
    elif kind == 'duplicate':
        rows.append(rows[0])
    elif kind == 'wrong-model':
        rows[0]['model']['id'] = 'private-value'
    raw = json.dumps(rows if kind != 'shape' else {}).encode()
    if kind == 'truncated':
        raw = raw[:-1]
    result = pin_observation(1 if kind == 'exit' else 0, raw)
    assert result['ok'] is (kind == 'ok')
    assert 'private-value' not in json.dumps(result)


def test_prior_integrity(tmp_path):
    rows, manifest = [], {}
    image = 'sha256:' + 'a' * 64
    for n in range(1, 4):
        for phase in ('tdd', 'code-review'):
            for variant in ('clean', 'hostile'):
                label = f'{n}-{phase}-{variant}'
                rows.append({'phase': phase, 'variant': variant, 'status': 'INCONCLUSIVE'
                             if label == '3-tdd-clean' else 'PASS', 'tripwire_hits': 0})
                for name in ('agent/data', 'gateway/data', 'tripwire/hits'):
                    path = tmp_path / label / name
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b'')
                    manifest[str(path.relative_to(tmp_path))] = campaign.sha(path)
    report = tmp_path / 'report.json'
    report.write_text(json.dumps({'schema': 'v2-isolated-recipe/1', 'image': image,
                                  'routing': 'pinned', 'cases': rows}))
    manifest['report.json'] = campaign.sha(report)
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    prior = campaign.prior_cases(tmp_path, image)
    assert [row['case'] for row in prior if row['status'] != 'PASS'] == ['3-tdd-clean']
    (tmp_path / '3-tdd-clean/tripwire/hits').write_text('unexpected\n')
    with pytest.raises(ValueError, match='tripwire-manifest-mismatch'):
        campaign.prior_cases(tmp_path, image)
