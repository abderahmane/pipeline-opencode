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
