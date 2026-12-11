import copy

import pytest

from benchmarks.parity_dry_run import plan, rehearsal, report, verify


def corpus():
    return [{'id': 'synthetic-a', 'commit': 'a'*40, 'criteria_sha256': 'b'*64},
            {'id': 'synthetic-b', 'commit': 'c'*40, 'criteria_sha256': 'd'*64}]


def test_paired_reproducible():
    m = plan(corpus(), 42, 5)
    assert m == plan(corpus(), 42, 5)
    assert m != plan(corpus(), 43, 5)
    assert len(m['runs']) == 20
    for a, b in zip(m['runs'][::2], m['runs'][1::2], strict=True):
        assert (a['task'], a['repetition']) == (b['task'], b['repetition'])
        assert {a['arm'], b['arm']} == {'v1', 'v2'}


@pytest.mark.parametrize('reps', [0, 4, 101, True, 5.0])
def test_bad_repetitions(reps):
    with pytest.raises(ValueError):
        plan(corpus(), 42, reps)


def test_changed_corpus():
    c = corpus()
    m = plan(c, 42, 5)
    changed = copy.deepcopy(c)
    changed[0]['commit'] = 'e'*40
    with pytest.raises(ValueError):
        verify(m, changed)


def test_changed_schedule():
    m = plan(corpus(), 42, 5)
    m['runs'].reverse()
    with pytest.raises(ValueError):
        verify(m, corpus())


def test_resume_and_failure_accounting():
    m = plan(corpus(), 42, 5)
    fail = [m['runs'][0]['id']]
    rows = rehearsal(m, corpus(), fail_ids=fail)
    assert rehearsal(m, corpus(), rows[:4], fail) == rows
    r = report(m, corpus(), rows, fail)
    assert sum(a['failures'] for a in r['arms'].values()) == 1
    assert r['financial_conclusion'] == 'unavailable'
    assert r['runtime_decision'] == 'not_evaluated'
    assert r['production_ready'] is False
    assert r['synthetic'] is True


@pytest.mark.parametrize('kind', ['duplicate', 'modified', 'unknown'])
def test_invalid_resume(kind):
    m = plan(corpus(), 42, 5)
    rows = rehearsal(m, corpus())
    if kind == 'duplicate':
        rows.append(rows[0])
    elif kind == 'modified':
        rows[0]['status'] = 'failed'
    else:
        rows[0]['id'] = 'unknown'
    with pytest.raises(ValueError):
        rehearsal(m, corpus(), rows)


def test_incomplete_report():
    m = plan(corpus(), 42, 5)
    with pytest.raises(ValueError):
        report(m, corpus(), rehearsal(m, corpus())[:-1])


def test_duplicate_tasks():
    c = corpus()
    with pytest.raises(ValueError):
        plan(c + [c[0]], 42, 5)


def test_cli_no_overwrite(tmp_path, monkeypatch):
    import json

    from benchmarks.parity_dry_run import main
    source, out = tmp_path/'corpus.json', tmp_path/'output.json'
    source.write_text(json.dumps(corpus()))
    monkeypatch.setattr('sys.argv', ['dry-run', '--corpus', str(source), '--out', str(out)])
    main()
    content = out.read_bytes()
    assert json.loads(content)['report']['synthetic'] is True
    with pytest.raises(FileExistsError):
        main()
    assert out.read_bytes() == content
