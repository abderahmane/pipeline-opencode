"""Portable synthetic receipts: no real provider, Docker or remote forge."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from test_v2_ext_ecc_catalog import export as export_fixture

from scripts import v2_ext_ecc_native as native
from scripts import v2_ext_runner_resume as resume

export = export_fixture

KEY = bytes.fromhex('23' * 32)
IMAGE = 'sha256:' + 'a' * 64
TREE = 'b' * 40


def witness(plan):
    proof = {'native_log_sha256': 'c' * 64, 'parent': 'parent',
             'verified': [{'id': 'call', 'name': 'v2-ecc-probe', 'result_sha256': 'd' * 64}],
             'command': {'event': 'v2-command', 'command': plan['command'], 'agent': plan['agent'],
                         'root': 'root', 'target': 'child' if plan['child'] else 'root'},
             'target_provider_session': 'child' if plan['child'] else 'root',
             'expanded_sha256': hashlib.sha256(plan['expected'].encode()).hexdigest(),
             'system_sha256': hashlib.sha256(plan['system'].encode()).hexdigest()}
    return {'schema': 'v3-ecc-native-case/1', 'case': plan['case'], 'covers': plan['covers'],
            'source_manifest_sha256': plan['source_manifest_sha256'], 'status': 'PASS', 'synthetic': True,
            'production_ready': False, 'real_inference_calls': 0, 'proof': proof,
            'witness_sha256': hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()}


@pytest.fixture
def setup(export, tmp_path):
    plans = native.plans(export())
    identity = resume.identity(plans, IMAGE, TREE)
    directory = tmp_path / 'first'
    directory.mkdir(mode=0o700)
    return plans, identity, directory / 'checkpoint.json'


def read(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def create(setup):
    plans, identity, path = setup
    return resume.Journal(path, KEY, identity, plans, native.valid_result)


def complete(journal, plan):
    journal.begin(plan['case'])
    journal.finish(plan['case'], witness(plan), 'e' * 64)


def restore(setup, tmp_path, **kw):
    plans, identity, path = setup
    out = tmp_path / 'second'
    out.mkdir(mode=0o700)
    return resume.Journal(out / 'checkpoint.json', KEY, identity, plans, native.valid_result,
                          source=path, expected_sha=read(path), **kw)


def test_transfer_reuses_only_verified_cases(setup, tmp_path):
    plans, _, path = setup
    journal = create(setup)
    complete(journal, plans[0])
    old = read(path)
    next_run = restore(setup, tmp_path)
    assert next_run.results() == {plans[0]['case']: witness(plans[0])}
    complete(next_run, plans[1])
    assert len(next_run.results()) == 2
    assert read(path) == old
    with pytest.raises(ValueError):
        next_run.begin(plans[0]['case'])


def test_interruption_requires_explicit_retry(setup, tmp_path):
    plans, identity, path = setup
    journal = create(setup)
    complete(journal, plans[0])
    journal.begin(plans[1]['case'])
    with pytest.raises(ValueError, match='interrupted'):
        restore(setup, tmp_path)
    target = tmp_path / 'second' / 'checkpoint.json'
    next_run = resume.Journal(target, KEY, identity, plans, native.valid_result,
                              source=path, expected_sha=read(path), retry_interrupted=True)
    assert next_run.results() == {plans[0]['case']: witness(plans[0])}
    complete(next_run, plans[1])
    payload = json.loads(target.read_text())['payload']
    assert [a['status'] for a in payload['attempts']] == ['PASS', 'INTERRUPTED', 'PASS']


def test_blocked_case_cannot_be_erased_by_resume(setup, tmp_path):
    plans, _, path = setup
    journal = create(setup)
    journal.begin(plans[0]['case'])
    journal.finish(plans[0]['case'], {'status': 'BLOCKED'}, None)
    with pytest.raises(ValueError, match='blocked'):
        restore(setup, tmp_path)
    assert json.loads(path.read_text())['payload']['attempts'][0]['status'] == 'BLOCKED'


def test_rejects_tampering_even_with_updated_file_hash(setup, tmp_path):
    plans, _, path = setup
    journal = create(setup)
    complete(journal, plans[0])
    row = json.loads(path.read_text())
    row['payload']['attempts'][0]['log_sha256'] = 'f' * 64
    path.write_text(json.dumps(row, sort_keys=True, separators=(',', ':')))
    with pytest.raises(ValueError, match='authentication'):
        restore(setup, tmp_path)


@pytest.mark.parametrize('field,value', [('image', 'sha256:' + 'f' * 64), ('engine_tree', 'c' * 40),
                                       ('plans_sha256', 'f' * 64)])
def test_identity_mismatch_rejected(setup, tmp_path, field, value):
    plans, identity, path = setup
    create(setup)
    target = tmp_path / 'second'
    target.mkdir(mode=0o700)
    with pytest.raises(ValueError, match='binding'):
        resume.Journal(target / 'checkpoint.json', KEY, {**identity, field: value}, plans, native.valid_result,
                       source=path, expected_sha=read(path))


def test_wrong_key_or_pinned_digest(setup, tmp_path):
    plans, identity, path = setup
    create(setup)
    target = tmp_path / 'second'
    target.mkdir(mode=0o700)
    for key, digest in ((b'x' * 32, read(path)), (KEY, 'a' * 64)):
        with pytest.raises(ValueError):
            resume.Journal(target / 'checkpoint.json', key, identity, plans, native.valid_result,
                           source=path, expected_sha=digest)
    assert not (target / 'checkpoint.json').exists()


def test_invalid_native_result_never_reusable(setup):
    plans, _, path = setup
    journal = create(setup)
    journal.begin(plans[0]['case'])
    row = witness(plans[0])
    row['production_ready'] = True
    journal.finish(plans[0]['case'], row, 'e' * 64)
    assert not journal.results()
    assert json.loads(path.read_text())['payload']['attempts'][0]['status'] == 'BLOCKED'


def test_key_permissions_and_links(tmp_path):
    key = tmp_path / 'key'
    key.write_text(KEY.hex())
    key.chmod(0o644)
    with pytest.raises(ValueError):
        resume.load_key(key)
    key.chmod(0o600)
    assert resume.load_key(key) == KEY
    link = tmp_path / 'link'
    link.symlink_to(key)
    with pytest.raises((ValueError, OSError)):
        resume.load_key(link)


def test_refuses_existing_destination(setup):
    create(setup)
    with pytest.raises((ValueError, FileExistsError)):
        create(setup)


def test_identity_ignores_fresh_markers_but_not_semantics(export):
    archive = export()
    first, second = native.plans(archive), native.plans(archive)
    assert resume.identity(first, IMAGE, TREE) == resume.identity(second, IMAGE, TREE)
    second[0]['expected'] += 'changed'
    assert resume.identity(first, IMAGE, TREE) != resume.identity(second, IMAGE, TREE)


def test_separate_process_reads_receipt(setup):
    plans, identity, path = setup
    journal = create(setup)
    complete(journal, plans[0])
    script = '''import json,sys
from pathlib import Path
from scripts import v2_ext_runner_resume as r
state=r.open_snapshot(Path(sys.argv[1]), bytes.fromhex(sys.stdin.readline().strip()),sys.argv[2])
print(json.dumps(state))'''
    output = subprocess.run([sys.executable, '-c', script, str(path), read(path)], input=KEY.hex()+'\n',
                            text=True, capture_output=True, check=True, cwd=Path(__file__).resolve().parents[1],
                            env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1])}, timeout=15)
    assert json.loads(output.stdout)['identity'] == identity
    assert KEY.hex() not in path.read_text()


def test_matrix_resumes_without_reexecuting_passed_cases(setup, tmp_path, monkeypatch):
    plans, _, path = setup
    journal = create(setup)
    seen = []

    def launch(_image, out, plan):
        seen.append(plan['case'])
        row = witness(plan)
        log = out / (plan['case'].replace(':', '-') + '.log')
        log.write_text('V2_RESULT ' + json.dumps(row) + '\n')
        log.chmod(0o600)
        return row

    monkeypatch.setattr(native, 'run_case', launch)
    first, second = plans[:2]
    report, ok = native.run_matrix(IMAGE, path.parent, plans, {first['case']}, journal)
    assert ok and report['passed'] == 1
    next_run = restore(setup, tmp_path)
    report, ok = native.run_matrix(IMAGE, next_run.path.parent, plans, {first['case'], second['case']}, next_run)
    assert ok and report['passed'] == 2 and report['reused_cases'] == [first['case']]
    assert seen == [first['case'], second['case']]
    assert report['production_ready'] is False and report['cross_runner_proven'] is False


def test_matrix_refuses_unbound_pass_and_stops(setup, monkeypatch):
    plans, _, path = setup
    journal = create(setup)
    seen = []

    def launch(_image, _out, plan):
        seen.append(plan['case'])
        return witness(plan)  # No corresponding private log.

    monkeypatch.setattr(native, 'run_case', launch)
    report, ok = native.run_matrix(IMAGE, path.parent, plans, {p['case'] for p in plans[:2]}, journal)
    assert not ok and report['passed'] == 0 and seen == [plans[0]['case']]
    assert json.loads(path.read_text())['payload']['attempts'][0]['status'] == 'BLOCKED'


def test_clean_tree_refuses_uncommitted_changes(tmp_path):
    def git(*args):
        return subprocess.run(['git', *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()

    git('init', '-q')
    (tmp_path / 'x').write_text('initial')
    git('add', 'x')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'initial')
    assert resume.clean_tree(tmp_path) == git('rev-parse', 'HEAD^{tree}')
    (tmp_path / 'x').write_text('modified')
    with pytest.raises(ValueError, match='clean Git checkout'):
        resume.clean_tree(tmp_path)
