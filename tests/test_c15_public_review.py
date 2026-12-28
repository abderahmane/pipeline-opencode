import base64
import hashlib
import io
import json
import tarfile

import pytest

from opencode_pipeline.v2_image_lock import digest
from scripts.v2_public_review import load_reviews, review_locked_public


def fixture(tmp_path):
    dep = tmp_path / 'dep'
    (dep / 'tarballs').mkdir(parents=True)
    archive = dep / 'tarballs/000000.tgz'
    body = b'public example expression, not a credential\n'
    with tarfile.open(archive, 'w:gz') as t:
        info = tarfile.TarInfo('package/example.js')
        info.size = len(body)
        t.addfile(info, io.BytesIO(body))
    integrity = 'sha512-' + base64.b64encode(hashlib.sha512(archive.read_bytes()).digest()).decode()
    manifest = {'dependencies': {'example': '1.0.0'}}
    (dep / 'package.json').write_text(json.dumps(manifest))
    (dep / 'package-lock.json').write_text(json.dumps({'lockfileVersion': 3, 'packages': {
        '': manifest, 'node_modules/example': {'resolved': 'https://registry.npmjs.org/example/-/example-1.0.0.tgz',
                                             'integrity': integrity}}}))
    finding = {'kind': 'finding', 'layer': 'new', 'path': 'node_modules/example/example.js',
               'rule': 'generic-api-key', 'line': 1, 'file_sha256': hashlib.sha256(body).hexdigest(),
               'value_sha256': hashlib.sha256(b'example expression').hexdigest()}
    finding['identity'] = digest(finding)
    review = {k: finding[k] for k in ('path', 'rule', 'line', 'file_sha256', 'value_sha256')}
    review |= {'package_integrity': integrity, 'reviewer': 'test-operator', 'reason': 'verified synthetic example',
               'date': '2026-12-23', 'reference': 'https://registry.npmjs.org/example'}
    registry = tmp_path / 'reviews.json'
    registry.write_text(json.dumps({'schema': 'v2-public-npm-review/1', 'entries': [review]}))
    scan = {'image': 'sha256:'+'a'*64, 'layers': [{'diff_id': 'base'}, {'diff_id': 'new'}]}
    base = {'scan': {'layers': [{'diff_id': 'base'}]}}
    return dep, registry, scan, base, finding


def test_review_exact_bytes_and_operator_approval(tmp_path):
    dep, registry, scan, base, finding = fixture(tmp_path)
    approved, candidates = review_locked_public(scan, base, {'remaining': [finding]}, 'test', dep, registry)
    assert len(approved) == len(candidates) == 1
    assert approved[0]['identity'] == finding['identity']
    assert approved[0]['status'] == 'PUBLIC_VERIFIED'
    registry.write_text('{"schema":"v2-public-npm-review/1","entries":[]}')
    approved, candidates = review_locked_public(scan, base, {'remaining': [finding]}, 'test', dep, registry)
    assert approved == [] and len(candidates) == 1


@pytest.mark.parametrize('change', ['sha', 'value', 'line', 'rule', 'layer', 'role', 'archive'])
def test_mutation_stays_unresolved(tmp_path, change):
    dep, registry, scan, base, f = fixture(tmp_path)
    role = 'test'
    if change == 'sha':
        f['file_sha256'] = 'f'*64
    elif change == 'value':
        f['value_sha256'] = 'f'*64
    elif change == 'line':
        f['line'] = 2
    elif change == 'rule':
        f['rule'] = 'other-rule'
    elif change == 'layer':
        f['layer'] = 'base'
    elif change == 'role':
        role = 'proxy'
    else:
        (dep / 'tarballs/000000.tgz').write_bytes(b'not the locked archive')
    f['identity'] = digest({k:v for k,v in f.items() if k != 'identity'})
    approved, _ = review_locked_public(scan, base, {'remaining': [f]}, role, dep, registry)
    assert approved == []


def test_default_registry_empty():
    assert load_reviews() == []


def change_archive(dep, finding, member, body, extra=None):
    archive = dep / 'tarballs/000000.tgz'
    with tarfile.open(archive, 'w:gz') as t:
        for name, data in [(member, body), *(extra or [])]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    lock_path = dep / 'package-lock.json'
    lock = json.loads(lock_path.read_text())
    integrity = 'sha512-' + base64.b64encode(hashlib.sha512(archive.read_bytes()).digest()).decode()
    lock['packages']['node_modules/example']['integrity'] = integrity
    lock_path.write_text(json.dumps(lock))
    finding['file_sha256'] = hashlib.sha256(body).hexdigest()
    finding['identity'] = digest({k: v for k, v in finding.items() if k != 'identity'})


def test_nonstandard_npm_root_and_independently_published_pin(tmp_path, monkeypatch):
    dep, registry, scan, base, f = fixture(tmp_path)
    # The actual observed pin is a published example, not a credential.
    pin = b'pL1+qb9HTMRZJmuC/bB/ZI9d302BYrrqiVuRyW+DGrU='
    body = b' *   Public key ping-sha256: ' + pin + b'\n'
    f['value_sha256'] = hashlib.sha256(pin.rstrip(b'=')).hexdigest()
    change_archive(dep, f, 'node/example.js', body)
    approved, candidates = review_locked_public(scan, base, {'remaining': [f]}, 'test', dep, registry)
    assert len(approved) == len(candidates) == 1
    assert approved[0]['reviewer'] == 'published-public-fingerprint'
    monkeypatch.setenv('V2_PUBLIC_FINGERPRINT_REVIEW', 'false')
    approved, candidates = review_locked_public(scan, base, {'remaining': [f]}, 'test', dep, registry)
    assert not approved and len(candidates) == 1


@pytest.mark.parametrize('mode', ['different-value', 'extra-root', 'traversal', 'different-context'])
def test_pin_not_general_secret_exemption(tmp_path, mode):
    dep, registry, scan, base, f = fixture(tmp_path)
    pin = b'pL1+qb9HTMRZJmuC/bB/ZI9d302BYrrqiVuRyW+DGrU='
    if mode == 'different-value':
        pin = base64.b64encode(b'x' * 32)
    body = (b'API key: ' if mode == 'different-context' else b' * Public key ping-sha256: ') + pin + b'\n'
    f['value_sha256'] = hashlib.sha256(pin).hexdigest()
    extra = [('other/file', b'x')] if mode == 'extra-root' else [('node/../other', b'x')] if mode == 'traversal' else []
    change_archive(dep, f, 'node/example.js', body, extra)
    approved, _ = review_locked_public(scan, base, {'remaining': [f]}, 'test', dep, registry)
    assert not approved


@pytest.mark.parametrize('relative,body,expected', [
    ('.coveralls.yml', b'repo_token: fixture-only\n', True),
    ('module.js.map', b'{"version":3,"sources":["module.js"],"mappings":""}', True),
    ('module.js.map', b'not a map', False),
    ('module.js', b'implementation code', False),
    ('nested/.coveralls.yml', b'repo_token: fixture-only\n', False),
])
def test_quarantine_only_verified_metadata(tmp_path, relative, body, expected):
    from scripts.v2_npm_quarantine import quarantine_plan
    dep, registry, scan, base, f = fixture(tmp_path)
    f['path'] = 'node_modules/example/' + relative
    change_archive(dep, f, 'package/' + relative, body)
    approved, candidates = review_locked_public(scan, base, {'remaining': [f]}, 'test', dep, registry)
    assert not approved
    result = quarantine_plan(dep, {'remaining': [f], 'public_review_candidates': candidates})
    assert bool(result) is expected
    assert quarantine_plan(dep, {'remaining': [f], 'public_review_candidates': []}) == []
    if expected:
        assert result[0]['file_sha256'] == hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize('mutated', [False, True])
def test_quarantine_executes_exact_removal_not_runtime_code(tmp_path, mutated):
    import shutil
    import subprocess

    from scripts.v2_npm_quarantine import REMOVE_SCRIPT
    node = shutil.which('node')
    if not node:
        pytest.skip('Node unavailable')
    pkg = tmp_path / 'node_modules/example'
    pkg.mkdir(parents=True)
    metadata = pkg / '.coveralls.yml'
    data = b'synthetic metadata'
    metadata.write_bytes(data + (b'changed' if mutated else b''))
    implementation = pkg / 'index.js'
    implementation.write_text('module.exports=1;')
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps([{'path':'node_modules/example/.coveralls.yml',
                                'file_sha256':hashlib.sha256(data).hexdigest()}]))
    script = tmp_path / 'remove.cjs'
    script.write_text(REMOVE_SCRIPT)
    result = subprocess.run([node, str(script), str(plan)], cwd=tmp_path, capture_output=True)
    assert (result.returncode != 0) is mutated
    assert metadata.exists() is mutated
    assert implementation.read_text() == 'module.exports=1;'
