"""Offline admission and dependency tests; no Docker or provider claim."""
import base64
import copy
import hashlib
import json
from pathlib import Path

import pytest

from opencode_pipeline.v2_image_lock import review_scan, sha
from scripts import v2_actions_prepare as prep
from scripts import v2_actions_node_deps as npm
from scripts.v2_ecc_evidence import import_proof
from tests.test_v2_ecc_evidence import package


def test_historical_inputs_are_exact():
    lock, reports, refs = prep.historical()
    assert set(reports) == set(lock['images'])
    assert set(refs) == set(reports) | {'ecc'}
    assert lock['policy_key'] != prep.policy_key()


def test_inherited_review_only_identical_layer_findings():
    _, reports, _ = prep.historical()
    old = reports['gateway']
    report = copy.deepcopy(old['scan'])
    report['image'] = 'sha256:' + '1'*64
    review = prep.inherited_review(report, old, json.loads(prep.REVIEW.read_text()))
    result = review_scan(report, review)
    assert result['status'] == 'PASS' or all(r['layer'] == 'config' for r in result['remaining'])
    report['layers'][0]['diff_id'] = 'sha256:' + '2'*64
    with pytest.raises(ValueError, match='ancestry'):
        prep.inherited_review(report, old, json.loads(prep.REVIEW.read_text()))


def test_joint_package_roundtrip_fixture(tmp_path):
    lock, files = package(tmp_path)
    proof = tmp_path/'package-source'; proof.mkdir()
    summary = json.loads(files['03-check/pipeline-check.json'])
    for name in ('pipeline-check.json', 'report.json'):
        (proof/name).write_bytes(files['03-check/'+name])
    for phase, row in zip(('dev','fix'),summary['stages'],strict=True):
        d=proof/row['run']; d.mkdir()
        for name in ('evidence.json','checkpoint.json','run-state.json','verified-export.tar'):
            (d/name).write_bytes(files['04-stages/'+phase+'/'+name])
        (proof/('probe-'+phase+'.json')).write_bytes(files['05-probes/probe-'+phase+'.json'])
    (proof/'probe.json').write_bytes(files['05-probes/probe.json'])
    lockfile=tmp_path/'lock.json'; lockfile.write_text(json.dumps(lock))
    z=tmp_path/'out.zip'; pin=prep.pack_joint(proof,lockfile,z,summary)
    dest=tmp_path/'checked'; dest.mkdir(mode=0o700)
    assert import_proof(z,pin,lock,dest).is_file()
    assert sha(z)==pin
    with pytest.raises(ValueError, match='fresh-ecc'):
        prep.pack_joint(proof,lockfile,tmp_path/'failed.zip',{'status':'FAIL'})


def locked():
    package={'dependencies':{'example':'1.0.0'}}
    integrity='sha512-'+base64.b64encode(hashlib.sha512(b'package').digest()).decode()
    lock={'lockfileVersion':3,'packages':{'':package,'node_modules/example':{
        'resolved':'https://registry.npmjs.org/example/-/example-1.0.0.tgz','integrity':integrity}}}
    return package,lock,integrity


def test_npm_lock_selection():
    package,lock,integrity=locked()
    assert npm.packages(package,lock)==[(lock['packages']['node_modules/example']['resolved'],integrity)]
    assert npm.packages({},None)==[]
    with pytest.raises(ValueError,match='lockfile-required'):
        npm.packages(package,None)


@pytest.mark.parametrize('field,value', [('resolved','https://other.example/a.tgz'),('integrity','sha1-abc'),('link',True)])
def test_npm_reject_unpinned_inputs(field,value):
    package,lock,_=locked();lock['packages']['node_modules/example'][field]=value
    with pytest.raises(ValueError):
        npm.packages(package,lock)


def test_npm_recipe_has_offline_scripts_disabled():
    recipe=npm.recipe('base:local')
    assert 'npm ci --offline --ignore-scripts' in recipe
    assert 'COPY --from=dependency-build /dependency-build/node_modules/ /node_modules/' in recipe
    assert 'USER 1000:1000' in recipe


def test_all_13_model_defaults():
    rows=dict(line.split('=',1) for line in (prep.ROOT/'.env.example').read_text().splitlines() if '=' in line and not line.startswith('#'))
    keys=('MODEL_DEV','MODEL_BRANCHE','MODEL_FIX','ECC_MODEL','ECC_MODEL_SECURITY','ECC_MODEL_REVIEW',
          'ECC_MODEL_COMMIT_MESSAGE','ECC_MODEL_BUILD_FIX','ACCEPTANCE_MODEL','DESIGN_REVIEW_MODEL',
          'DESIGN_REVIEW_MODEL_DESIGN','DESIGN_REVIEW_MODEL_REQUIREMENTS','DESIGN_REVIEW_MODEL_SECURITY')
    assert all(rows[k]=='opencode/big-pickle' for k in keys)


def test_build_failure_logs_docker_output(tmp_path, capsys):
    class FailedDocker:
        def result(self, *args, **kwargs):
            assert args[0] == 'build'
            assert kwargs['merge_stderr'] is True
            return 17, b'build step failed\nModuleNotFoundError: example\ninvalid byte: \xff\n::error::example'

    with pytest.raises(ValueError, match='^derived-image-build-failed-gateway$'):
        prep.build(FailedDocker(), tmp_path / 'gateway')
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        'Docker build [gateway] exit code: 17',
        'Docker build [gateway] | build step failed',
        'Docker build [gateway] | ModuleNotFoundError: example',
        'Docker build [gateway] | invalid byte: \ufffd',
        'Docker build [gateway] | ::error::example',
    ]



def test_gateway_copied_package_imports_outside_checkout(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    context = tmp_path / 'gateway'
    staged = context / 'gateway-src'
    unrelated = tmp_path / 'unrelated'
    unrelated.mkdir()

    def inspect_build(docker, actual):
        assert actual == context
        recipe = (actual / 'Dockerfile').read_text().splitlines()
        assert recipe[:4] == [
            'FROM pinned:base',
            'WORKDIR /opt/r10',
            'ENV PYTHONPATH=/opt/r10 PYTHONDONTWRITEBYTECODE=1',
            'COPY gateway-src/ /opt/r10/',
        ]
        assert (staged / 'scripts/__init__.py').is_file()
        for folder, names in prep.GATEWAY_SOURCES:
            for name in names:
                assert (staged / folder / name).read_bytes() == (prep.ROOT / folder / name).read_bytes()
        # Run the actual Dockerfile smoke expression against only the staged
        # sources, with the container path mapped to the temporary directory.
        prefix = 'RUN python3 -c "'
        assert recipe[4].startswith(prefix) and recipe[4].endswith('"')
        program = recipe[4][len(prefix):-1].replace('/opt/r10', str(staged))
        env = dict(os.environ, PYTHONPATH=str(staged), PYTHONDONTWRITEBYTECODE='1')
        subprocess.run([sys.executable, '-P', '-c', program], cwd=unrelated,
                       env=env, check=True, capture_output=True)
        return 'staged-image'

    monkeypatch.setattr(prep, 'build', inspect_build)
    assert prep.gateway(None, 'pinned:base', context) == 'staged-image'
