from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from scripts import v2_independent_sessions as independent
from scripts import v2_pack_review as pack
from scripts.v2_campaign_resume import Checkpoints, inventory, write_json
from scripts.v2_confined_sessions import audit_capture
from scripts.v2_offline_qualification import junit_counts
from tests.test_v2_confined_campaign import captured, transcript  # noqa: F401


def archive(name='data/opencode.db', data=b'database', kind=tarfile.REGTYPE):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.USTAR_FORMAT) as tar:
        row = tarfile.TarInfo(name)
        row.type = kind
        row.size = len(data) if kind == tarfile.REGTYPE else 0
        tar.addfile(row, io.BytesIO(data) if row.size else None)
    return buf.getvalue()


def test_reader_scripts_compile():
    compile(independent.EXPORT, '<export>', 'exec')
    compile(independent.READER, '<reader>', 'exec')


def test_snapshot_inventory():
    assert independent.snapshot_manifest(archive()) == {'data/opencode.db': hashlib.sha256(b'database').hexdigest()}


@pytest.mark.parametrize('name,kind', [('config/secret', tarfile.REGTYPE), ('../bad', tarfile.REGTYPE),
                                       ('data/link', tarfile.SYMTYPE), ('state/only', tarfile.REGTYPE),
                                       ('data/.env', tarfile.REGTYPE)])
def test_snapshot_reject(name, kind):
    with pytest.raises(ValueError):
        independent.snapshot_manifest(archive(name, kind=kind))


@pytest.mark.parametrize('mode', ['pass', 'changed', 'secret', 'bad-pages', 'cleanup'])
def test_acquire_simulated(tmp_path, monkeypatch, mode):
    calls = []
    reads = 0

    def fake(*args, **kwargs):
        nonlocal reads
        calls.append(args)
        data = b''
        code = 0
        if args[-1] == independent.EXPORT:
            reads += 1
            data = archive(data=b'secret' if mode == 'secret' else b'changed' if mode == 'changed' and reads == 2 else b'database')
        elif args[0] == 'run':
            assert args[args.index('--network')+1] == 'none'
            assert '--read-only' in args and '--pull' in args and '-v' not in args
            assert kwargs['input_bytes'] == archive()
            data = b'{}' if mode == 'bad-pages' else b'[{"route":"fixture"}]'
        elif args[0] == 'inspect':
            code = 0 if mode == 'cleanup' else 1
        return CompletedProcess(args, code, data, b'')

    monkeypatch.setattr(independent, 'docker', fake)
    result = independent.acquire('agent', 'sha256:'+'a'*64, '{}', tmp_path, forbidden=(b'secret',))
    assert result['status'] == ('PASS' if mode == 'pass' else 'VIOLATION' if mode == 'secret' else 'INCONCLUSIVE')
    assert not result['qualified']
    assert (tmp_path/'independent-pages.json').exists() is (mode in ('pass', 'cleanup'))
    assert not list(tmp_path.glob('*.tar'))


@pytest.mark.parametrize('mode', ['pass', 'digest', 'live', 'truncated', 'violation', 'missing'])
def test_compare_reader(tmp_path, captured, mode):  # noqa: F811
    pages, ledger = transcript(captured)
    live = audit_capture(pages, ledger, 'tdd')
    raw = json.dumps(pages, ensure_ascii=False, sort_keys=True).encode()
    receipt = {'status': 'PASS', 'independent_reader': True, 'reader_pages_sha256': hashlib.sha256(raw).hexdigest()}
    if mode == 'digest':
        receipt['reader_pages_sha256'] = 'wrong'
    elif mode == 'live':
        live = {**live, 'pages': 0}
    elif mode == 'truncated':
        raw = b'[]'
        receipt['reader_pages_sha256'] = hashlib.sha256(raw).hexdigest()
    elif mode == 'violation':
        receipt['status'] = 'VIOLATION'
    if mode != 'missing':
        (tmp_path/'independent-pages.json').write_bytes(raw)
    result = independent.compare_reader(tmp_path, receipt, ledger, 'tdd', live)
    assert result['status'] == ('PASS' if mode == 'pass' else 'VIOLATION' if mode == 'violation' else 'INCONCLUSIVE')
    assert not result['qualified']


def make_pack(root: Path):
    root.mkdir(mode=0o700)
    identity = {'image': 'sha256:'+'a'*64, 'seccomp_sha256': 'b'*64}
    plan = dict.fromkeys(pack.PLAN_KEYS, False)
    labels = pack.expected_steps(plan, [])
    rows = []
    with Checkpoints(root, identity, resume=False) as cp:
        for label in labels:
            _, attempt = cp.select(label)
            row = {'status': 'PASS', 'proof': label}
            cp.commit(label, attempt, row)
            rows.append({'step': label, **row, 'cached_receipt': False})
    report = {'schema': 'v2-qualification-preliminary/1', **identity, 'identity': identity, 'plan': plan,
              'steps': rows, 'status': 'PRELIMINARY_PASS', 'remaining': ['real'], 'qualified': False,
              'production_ready': False, 'pilot_only': True}
    write_json(root/'report.json', report)
    write_json(root/'manifest.json', inventory(root))
    return report


@pytest.mark.parametrize('mode', ['pass', 'missing', 'summary', 'tamper', 'receipt', 'extra', 'violation', 'replay', 'promotion'])
def test_q9_pack(tmp_path, monkeypatch, mode):
    root = tmp_path/'pack'
    report = make_pack(root)
    monkeypatch.setattr(pack, 'replay_campaign', lambda _: {'status': 'INCONCLUSIVE' if mode == 'replay' else 'PASS'})
    if mode == 'missing':
        report['steps'].pop()
    elif mode == 'summary':
        report['steps'][0]['proof'] = 'wrong'
    elif mode == 'receipt':
        p = root/'steps'/report['steps'][0]['step']/'000001'/'receipt.json'
        data = json.loads(p.read_text())
        data['key'] = 'wrong'
        write_json(p, data)
    elif mode == 'extra':
        (root/'steps'/'extra').mkdir()
    elif mode == 'violation':
        label = report['steps'][0]['step']
        with Checkpoints(root, report['identity'], resume=True) as cp:
            attempt = root/'steps'/label/'000002'
            attempt.mkdir()
            cp.commit(label, attempt, {'status':'VIOLATION'})
    elif mode == 'promotion':
        report['production_ready'] = True
    write_json(root/'report.json', report)
    old = root/'manifest.json'
    old.unlink()
    write_json(old, inventory(root))
    if mode == 'tamper':
        (root/'report.json').write_text('{}')
    result = pack.review(root)
    assert result['status'] == ('PASS' if mode == 'pass' else 'VIOLATION' if mode == 'violation' else 'INCONCLUSIVE'), result
    assert not result['qualified'] and not result['production_ready']


def test_q0_duplicate_junit(tmp_path):
    path = tmp_path/'suite.xml'
    path.write_text('<testsuite tests="2" failures="0" errors="0" skipped="0"><testcase name="x"/><testcase name="x"/></testsuite>')
    with pytest.raises(ValueError, match='junit-test-identity'):
        junit_counts(path)


def test_q0_source_mutation_blocks(tmp_path, monkeypatch):
    from scripts import v2_offline_qualification as offline

    identities = iter(['before', 'after'])
    monkeypatch.setattr(offline.qualification_readiness, 'content_manifest', lambda _: next(identities))
    monkeypatch.setattr(offline.importlib.metadata, 'version', lambda name: offline.PINNED[name])

    def run(module, args, log, timeout):
        log.write_text('fixture')
        if module == 'pytest':
            path = Path(next(x.split('=', 1)[1] for x in args if x.startswith('--junitxml=')))
            path.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="ok"/></testsuite>')
            from tests.test_v2_offline_qualification import event_file

            event_file(path.with_name('pytest-events.json'), classname='', name='ok')
        return {'exit': 0, 'status': 'PASS'}

    monkeypatch.setattr(offline, 'run_module', run)
    report = offline.quality(tmp_path/'q0')
    assert report['status'] == 'INCONCLUSIVE' and report['source_unchanged'] is False
