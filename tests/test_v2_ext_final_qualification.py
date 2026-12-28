"""Contracts for the unified offline/native V2 qualification."""
import base64
import hashlib
import json
import zipfile

import pytest

from scripts import v2_ext_final_qualification as final


class DockerFixture:
    def __init__(self, files):
        self.files = files
        self.calls = []

    def command(self, *args, **kwargs):
        self.calls.append(args)
        return json.dumps({n: base64.b64encode(b).decode() for n, b in self.files.items()}).encode()


def test_export_only_pinned_bytes(tmp_path):
    files = {'package.json': b'{}', 'scripts/lib/path-safety.js': b'fixture'}
    pins = {n: hashlib.sha256(b).hexdigest() for n, b in files.items()}
    docker = DockerFixture(files)
    archive, extracted = final.export_sources(docker, tmp_path, pins)
    with zipfile.ZipFile(archive) as z:
        assert set(z.namelist()) == set(files)
        assert all(z.read(n) == b for n, b in files.items())
    assert all((extracted / n).read_bytes() == b for n, b in files.items())
    args = docker.calls[0]
    assert args[args.index('--network') + 1] == 'none'
    assert args[args.index('--pull') + 1] == 'never'
    assert args[args.index('--user') + 1] == '1000:1000'
    assert set(json.loads(args[-1])) == set(files)


@pytest.mark.parametrize('files', [{}, {'package.json': b'changed'}, {'package.json': b'{}', 'extra': b'x'}])
def test_refuse_wrong_export(tmp_path, files):
    pins = {'package.json': hashlib.sha256(b'{}').hexdigest()}
    with pytest.raises(ValueError):
        final.export_sources(DockerFixture(files), tmp_path, pins)
    assert not (tmp_path / 'ecc-source.zip').exists()


def test_matrix_requires_all_exact_cases():
    names = ['command:a', 'agent:b', 'tool:c']
    rows = [{'case': n, 'status': 'PASS'} for n in names]
    report = {'status': 'PASS_SYNTHETIC_NATIVE', 'passed': 3, 'cases': rows,
              'synthetic': True, 'production_ready': False, 'real_provider_qualified': False,
              'original_plugins_qualified': False, 'publication_authorized': False}
    assert final.matrix_complete(report, names)
    for bad in ({**report, 'passed': 2}, {**report, 'cases': rows[:-1]},
                {**report, 'cases': [rows[0], rows[0], rows[2]]},
                {**report, 'production_ready': True},
                {**report, 'real_provider_qualified': True},
                {**report, 'cases': [*rows[:-1], {'case': names[-1], 'status': 'BLOCKED'}]}):
        assert not final.matrix_complete(bad, names)


def test_source_test_xml_rejects_skips(tmp_path):
    path = tmp_path / 'test.xml'
    path.write_text('<testsuite><testcase name="a"/><testcase name="b"><skipped/></testcase></testsuite>')
    with pytest.raises(ValueError):
        final.require_source_tests(path, 2)
    path.write_text('<testsuite><testcase name="a"/><testcase name="b"/></testsuite>')
    assert final.require_source_tests(path, 2) == 2
    with pytest.raises(ValueError):
        final.require_source_tests(path, 3)


def test_derived_image_keeps_exact_base_layers_and_candidate_policy():
    base = {'RootFS': {'Layers': ['a', 'b']}}
    row = {'RootFS': {'Layers': ['a', 'b', 'c']}, 'Os': 'linux', 'Architecture': 'amd64',
           'Config': {'User': '1000:1000', 'Entrypoint': ['/usr/local/bin/opencode'],
                      'Labels': {'org.opencode.scope': 'v2-native-direct-candidate',
                                 'org.opencode.production-ready': 'false'}}}
    final.verify_derived(base, row)
    for bad in ({**row, 'RootFS': {'Layers': ['a', 'c']}}, {**row, 'Architecture': 'arm64'},
                {**row, 'Config': {**row['Config'], 'User': 'root'}},
                {**row, 'Config': {**row['Config'], 'Labels': {}}}):
        with pytest.raises(ValueError):
            final.verify_derived(base, bad)
