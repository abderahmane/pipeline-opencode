"""Offline admission and dependency tests; no Docker or provider claim."""
import base64
import copy
import hashlib
import json
from pathlib import Path

import pytest

from opencode_pipeline.v2_image_lock import review_scan, sha
from scripts import v2_actions_node_deps as npm
from scripts import v2_actions_prepare as prep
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
    proof = tmp_path/'package-source'
    proof.mkdir()
    summary = json.loads(files['03-check/pipeline-check.json'])
    for name in ('pipeline-check.json', 'report.json'):
        (proof/name).write_bytes(files['03-check/'+name])
    for phase, row in zip(('dev','fix'),summary['stages'],strict=True):
        d=proof/row['run']
        d.mkdir()
        for name in ('evidence.json','checkpoint.json','run-state.json','verified-export.tar'):
            (d/name).write_bytes(files['04-stages/'+phase+'/'+name])
        (proof/('probe-'+phase+'.json')).write_bytes(files['05-probes/probe-'+phase+'.json'])
    (proof/'probe.json').write_bytes(files['05-probes/probe.json'])
    lockfile=tmp_path/'lock.json'
    lockfile.write_text(json.dumps(lock))
    z=tmp_path/'out.zip'
    pin=prep.pack_joint(proof,lockfile,z,summary)
    dest=tmp_path/'checked'
    dest.mkdir(mode=0o700)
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
    package,lock,_=locked()
    lock['packages']['node_modules/example'][field]=value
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


def test_gateway_permissions_under_private_controller_umask(monkeypatch):
    import os
    import stat
    import subprocess
    import sys
    import tempfile

    # Docker copies the public contents into /opt/r10, not the private
    # controller's ancestors. Reproduce that layout outside the checkout.
    with tempfile.TemporaryDirectory(prefix='gateway-permissions-') as folder:
        parent = Path(folder)
        parent.chmod(0o755)
        context = parent / 'gateway'

        def inspect_build(docker, actual):
            assert stat.S_IMODE(actual.stat().st_mode) == 0o700
            staged = actual / 'gateway-src'
            assert stat.S_IMODE(staged.stat().st_mode) == 0o755
            for path in staged.rglob('*'):
                assert stat.S_IMODE(path.stat().st_mode) == (0o755 if path.is_dir() else 0o644)
            # Model the COPY destination, which is accessible to UID 1000.
            copied = parent / 'image-root'
            import shutil
            shutil.copytree(staged, copied)
            program = (actual / 'Dockerfile').read_text().splitlines()[-1]
            prefix = 'RUN python3 -c "'
            assert program.startswith(prefix) and program.endswith('"')
            program = program[len(prefix):-1].replace('/opt/r10', str(copied))
            env = dict(os.environ, PYTHONPATH=str(copied), PYTHONDONTWRITEBYTECODE='1')
            # On a privileged test host exercise the real unprivileged UID;
            # otherwise the mode assertions still enforce cross-UID access.
            identity = dict(user=1000, group=1000, extra_groups=[]) if os.geteuid() == 0 else {}
            subprocess.run([sys.executable, '-P', '-c', program], cwd=copied,
                           env=env, check=True, capture_output=True, **identity)
            return 'staged-image'

        monkeypatch.setattr(prep, 'build', inspect_build)
        previous = os.umask(0o077)
        try:
            assert prep.gateway(None, 'pinned:base', context) == 'staged-image'
            # The preparation must not relax the controller's umask.
            secret = parent / 'private-key'
            secret.write_text('test-only')
            assert stat.S_IMODE(secret.stat().st_mode) == 0o600
        finally:
            os.umask(previous)


def test_public_package_name_warnings_do_not_mask_content_findings(capsys):
    old = {'scan': {'layers': [{'diff_id': 'sha256:' + 'a'*64}]}}
    new = {'layers': [*old['scan']['layers'], {'diff_id': 'sha256:' + 'b'*64}]}
    original = old['scan']['layers'][0]['diff_id']
    added = new['layers'][1]['diff_id']
    name = {'kind': 'sensitive-name', 'layer': added, 'path': 'usr/lib/node_modules/npm/.npmrc', 'identity': '1'*64}
    secret = {'kind': 'finding', 'layer': added, 'path': name['path'], 'identity': '2'*64,
              'rule': 'generic-api-key', 'line': 1, 'value_sha256': '3'*64}
    inherited = dict(name, layer=original, identity='4'*64)
    config = dict(secret, layer='config', identity='5'*64)
    resolution = {'status': 'FAIL', 'unresolved': 4, 'resolved': 0, 'remaining': [name, secret, inherited, config]}
    result = prep.package_name_advisories(new, old, resolution, 'test')
    assert result['remaining'] == [secret, inherited, config]
    assert result['status'] == 'FAIL' and result['unresolved'] == 3
    assert result['public_package_name_advisories'] == [name]
    assert prep.package_name_advisories(new, old, resolution, 'gateway') is resolution
    clean = prep.package_name_advisories(new, old, resolution | {'remaining': [name], 'unresolved': 1}, 'test')
    assert clean['status'] == 'PASS' and clean['unresolved'] == 0
    assert clean['resolved'] == 0  # not a fabricated manual approval
    prep.report_findings('test', result)
    log = capsys.readouterr().out
    assert 'generic-api-key' in log and 'public-package-name-advisory' in log
    assert 'value_sha256' not in log and '3'*64 not in log


def test_opaque_key_store_remains_blocking_in_public_package_layer():
    old = {'scan': {'layers': []}}
    scan = {'layers': [{'diff_id': 'sha256:' + 'a'*64}]}
    row = {'kind': 'sensitive-name', 'layer': scan['layers'][0]['diff_id'], 'path': 'node_modules/example/fixture.p12', 'identity': 'a'*64}
    result = prep.package_name_advisories(scan, old, {'remaining': [row], 'unresolved': 1, 'status': 'FAIL'}, 'test')
    assert result['remaining'] == [row] and result['status'] == 'FAIL'


def test_runtime_preparation_does_not_qualify_or_generate_proof(monkeypatch, tmp_path):
    from opencode_pipeline.v2_image_lock import load_lock, load_runtime_manifest
    scanner_sha = json.loads((prep.OLD / 'agent-image.lock.json').read_text())['scanner_sha256']
    class FakeDocker:
        def command(self, *args, **kwargs):
            pytest.fail('unexpected docker command: ' + str(args))
    def forbid(*args, **kwargs):
        pytest.fail('qualification invoked during operation')
    monkeypatch.setattr(prep, 'Docker', FakeDocker)
    monkeypatch.setattr(prep, 'host', lambda *_: None)
    monkeypatch.setattr(prep, 'historical', forbid)
    monkeypatch.setattr(prep, 'qualify_image', forbid)
    monkeypatch.setattr(prep, 'check_pipeline', forbid)
    monkeypatch.setattr(prep, 'import_proof', forbid)
    monkeypatch.setattr(prep, 'policy_key', forbid)
    monkeypatch.setattr(prep, 'restore_pinned', lambda *_: {r: 'sha256:' + str(i)*64 for i, r in enumerate((*prep.ROLES, 'ecc'), 1)})
    monkeypatch.setattr(prep, 'copy_scanner', lambda d, i, p, h: p.write_bytes(b'test scanner'))
    monkeypatch.setattr(prep, 'ecc_source', lambda d, i, p: p.write_bytes(b'test ecc'))
    monkeypatch.setattr(prep, 'gateway', forbid)
    monkeypatch.setattr(prep, 'build', lambda d, ctx, **kw: 'sha256:' + ('7' if ctx.name == 'test' else '8')*64)
    out = tmp_path / 'resources'
    phases = []
    result = prep.prepare(out, 'node', 'opencode', 'https://opencode.ai/inference/openai/v1', phases.append, qualification=False)
    assert result['qualification'] == 'NOT_PERFORMED'
    assert phases == ['restore-pinned-images', 'extract-pinned-scanner-and-ecc', 'native-opencode-client', 'build-node-test-toolchain', 'build-proxy', 'runtime-resources-prepared']
    assert (out/'build-contexts/proxy/allowlist.txt').read_text() == 'opencode.ai\nmodels.dev\nmodels.opencode.ai\n'
    assert not (out/'ecc-joint-evidence.zip').exists()
    assert not (out/'test-image.json').exists()
    monkeypatch.setattr('opencode_pipeline.v2_image_lock.scanner_identity', lambda *_: None)
    row = load_runtime_manifest(out/'agent-image.lock.json', out/'seccomp.json', out/'gitleaks', scanner_sha)
    assert row['status'] == 'UNQUALIFIED' and row['content_key'] == result['lock']
    with pytest.raises(ValueError, match='image-lock-invalid'):
        load_lock(out/'agent-image.lock.json', out/'seccomp.json', out/'gitleaks', scanner_sha)
    row['images']['test']['image_id'] = 'sha256:' + '9'*64
    (out/'agent-image.lock.json').write_text(json.dumps(row))
    with pytest.raises(ValueError, match='runtime-image-manifest-invalid'):
        load_runtime_manifest(out/'agent-image.lock.json', out/'seccomp.json', out/'gitleaks', scanner_sha)


@pytest.mark.parametrize('reason,expected', [
    ('image-layer-inventory', 'image-layer-inventory'),
    ('scanner-fingerprint-path', 'scanner-fingerprint-path'),
    ('private-untrusted-value', 'unclassified-scan-error'),
    (None, 'unclassified-scan-error'),
])
def test_partial_scan_not_misreported_as_layer_ancestry(monkeypatch, tmp_path, reason, expected):
    class FakeDocker:
        def command(self, *args, **kwargs):
            assert args[0] == 'save'
            Path(args[2]).write_bytes(b'fixture')
    def forbidden(*args, **kwargs):
        pytest.fail('partial scan must never enter review or smoke')
    monkeypatch.setattr(prep, 'image_scan', lambda *a, **k: {
        'status':'INCONCLUSIVE', 'error':'ValueError', 'error_reason':reason,
        'diagnostics_complete':False, 'layers':[]})
    monkeypatch.setattr(prep, 'inherited_review', forbidden)
    monkeypatch.setattr(prep, 'smoke', forbidden)
    with pytest.raises(ValueError, match='^derived-image-scan-incomplete:' + expected + '$'):
        prep.qualify_image(FakeDocker(), 'sha256:'+'1'*64, 'gateway', {'scan': {}}, tmp_path,
                           tmp_path/'scanner', {'scanner_sha256':'2'*64}, tmp_path/'build.json')
    assert (tmp_path/'gateway-scan.json').is_file()
    assert not (tmp_path/'gateway.tar').exists()
    assert not (tmp_path/'gateway-image.json').exists()


def just_diff_case():
    base_layer = 'sha256:' + 'a'*64
    layer = 'sha256:' + 'b'*64
    files = [
        ('index.mjs', 79, '2d3eef1b11e8da9dcd695711f8fe468b7320058652196b82290c53321cecfb93'),
        ('index.cjs', 84, '1b73ffb5cba2f5ba219ef8fff57f9b34f77d7dd4b0229f6396c022f796e7993d'),
    ]
    values = ['ae3f07e6360d7dd1659f31f82ec070fb390a25bc6a127485f9bf60828f4aff7f',
              '59e3fbea8ff197e5558e16ef0ffb5c5b02eb412a1b35c7683874d363cd902dff']
    fps = [{'path': 'usr/lib/node_modules/npm/node_modules/just-diff/' + name,
            'rule': 'generic-api-key', 'line': line + 2*i, 'file_sha256': file_hash,
            'value_sha256': value_hash}
           for name, line, file_hash in files for i, value_hash in enumerate(values)]
    empty = {'finding_count': 0, 'fingerprints': [], 'status': 'PASS'}
    base = {'scan': {'layers': [{'diff_id': base_layer, 'scan': empty}]}}
    scan = {'image': 'sha256:' + 'c'*64, 'status': 'VIOLATION', 'diagnostics_complete': True,
            'config_scan': empty, 'sensitive_names': 0, 'layers': [*base['scan']['layers'],
                {'diff_id': layer, 'scan': {'finding_count': len(fps), 'fingerprints': fps, 'status': 'VIOLATION'}}]}
    review = {'schema': 'r10-image-review/1', 'entries': []}
    return base, scan, review


def resolve_just_diff(base, scan, review, role='test'):
    first = review_scan(scan, review)
    entries = prep.reviewed_just_diff(scan, base, first, role)
    return entries, review_scan(scan, review | {'entries': entries})


def test_just_diff_four_exact_content_reviews():
    base, scan, review = just_diff_case()
    entries, result = resolve_just_diff(base, scan, review)
    assert len(entries) == result['resolved'] == 4
    assert result['status'] == 'PASS'
    assert all(e['image'] == scan['image'] and e['status'] == 'PUBLIC_VERIFIED' for e in entries)
    # Different legitimate layer/image identity still requires a fresh exact review.
    scan['layers'][-1]['diff_id'] = 'sha256:' + 'd'*64
    scan['image'] = 'sha256:' + 'e'*64
    new, result = resolve_just_diff(base, scan, review)
    assert result['status'] == 'PASS' and len(new) == 4
    assert {e['identity'] for e in entries}.isdisjoint(e['identity'] for e in new)


@pytest.mark.parametrize('key,value', [('path', 'node_modules/just-diff/index.mjs'),
    ('rule', 'other-rule'), ('line', 80), ('file_sha256', '0'*64), ('value_sha256', '1'*64)])
def test_just_diff_changed_fingerprint_remains_blocking(key, value):
    base, scan, review = just_diff_case()
    scan['layers'][-1]['scan']['fingerprints'][0][key] = value
    entries, result = resolve_just_diff(base, scan, review)
    assert len(entries) == 3 and result['unresolved'] == 1 and result['status'] == 'FAIL'


@pytest.mark.parametrize('role', ['agent', 'helper', 'gateway', 'proxy'])
def test_just_diff_not_reviewed_for_other_roles(role):
    base, scan, review = just_diff_case()
    entries, result = resolve_just_diff(base, scan, review, role)
    assert not entries and result['unresolved'] == 4


def test_just_diff_config_inherited_and_ambiguous_matches_remain_blocking():
    base, scan, review = just_diff_case()
    scan['config_scan'] = copy.deepcopy(scan['layers'][-1]['scan'])
    base['scan']['layers'].append(copy.deepcopy(scan['layers'][-1]))
    entries, result = resolve_just_diff(base, scan, review)
    assert not entries and result['unresolved'] == 8
    base, scan, review = just_diff_case()
    other = copy.deepcopy(scan['layers'][-1])
    other['diff_id'] = 'sha256:' + 'f'*64
    scan['layers'].append(other)
    entries, result = resolve_just_diff(base, scan, review)
    assert not entries and result['unresolved'] == 8


def test_just_diff_does_not_hide_additional_real_finding():
    base, scan, review = just_diff_case()
    layer = scan['layers'][-1]['scan']
    layer['fingerprints'].append(layer['fingerprints'][0] | {'line': 100, 'value_sha256': '9'*64})
    layer['finding_count'] += 1
    entries, result = resolve_just_diff(base, scan, review)
    assert len(entries) == 4 and result['unresolved'] == 1 and result['status'] == 'FAIL'


@pytest.mark.parametrize('policy,second_fails', [('true', False), ('false', False), ('true', True)])
def test_quarantine_rebuild_and_rescan_once(monkeypatch, tmp_path, policy, second_fails):
    from scripts import v2_npm_quarantine
    old, _, _ = prep.historical()
    original = {r: old['images'][r]['image_id'] for r in prep.ROLES}
    original['ecc'] = 'sha256:' + '9'*64
    base_id = 'sha256:' + '5'*64
    first_id = 'sha256:' + '6'*64
    final_id = 'sha256:' + '7'*64
    proxy_id = 'sha256:' + '8'*64
    class FakeDocker:
        def command(self, *args, **kwargs):
            assert args[0] in ('tag', 'run')
    monkeypatch.setenv('V2_NPM_METADATA_QUARANTINE', policy)
    monkeypatch.setattr(prep, 'Docker', FakeDocker)
    monkeypatch.setattr(prep, 'host', lambda *_: None)
    monkeypatch.setattr(prep, 'restore_pinned', lambda *_: original.copy())
    monkeypatch.setattr(prep, 'copy_scanner', lambda d, i, p, h: p.write_bytes(b'test scanner'))
    monkeypatch.setattr(prep, 'ecc_source', lambda d, i, p: p.write_bytes(b'test ecc'))
    monkeypatch.setattr(prep, 'image_id', lambda *_: base_id)
    def stage_deps(source, commit, files, context, scanner, sha):
        context.mkdir()
        return True
    monkeypatch.setattr(npm, 'stage', stage_deps)
    calls = []
    def build(docker, context, **kw):
        calls.append(context.name)
        if context.name == 'test':
            return base_id
        if context.name == 'proxy':
            return proxy_id
        return final_id if (context / 'quarantine-plan.json').exists() else first_id
    monkeypatch.setattr(prep, 'build', build)
    monkeypatch.setattr(v2_npm_quarantine, 'quarantine_plan', lambda *a: [{'path':'node_modules/example/a.js.map'}])
    scanned = []
    def qualify(docker, image, role, report, out, scanner, old, buildfile):
        scanned.append((role, image))
        assert json.loads(buildfile.read_text())['images'][role] == image
        if role == 'test' and (image == first_id or second_fails):
            prep.write_json(out / 'test-review.json', {'remaining': []})
            prep.write_json(out / 'test-scan.json', {'status': 'VIOLATION'})
            raise ValueError('new-image-unreviewed-findings-test')
        return {'image_id': image, 'status': 'PASS', 'unresolved': 0}
    monkeypatch.setattr(prep, 'qualify_image', qualify)
    args = (tmp_path / 'resources', 'node', 'opencode', 'https://opencode.ai/inference/openai/v1', lambda *_: None)
    kwargs = {'source': tmp_path, 'qualification': False, 'scan_runtime': True}
    if policy == 'false' or second_fails:
        with pytest.raises(ValueError, match='image-qualification-failed-test'):
            prep.prepare(*args, **kwargs)
    else:
        result = prep.prepare(*args, **kwargs)
        assert result['qualification'] == 'IMAGES_ONLY'
        assert json.loads((args[0] / 'registry.json').read_text())['test'] == final_id
    assert calls.count('node-dependencies') == (2 if policy == 'true' else 1)
    assert [image for role, image in scanned if role == 'test'] == ([first_id, final_id] if policy == 'true' else [first_id])
