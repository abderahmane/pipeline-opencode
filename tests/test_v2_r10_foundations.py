from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from opencode_pipeline import ecc_v2
from opencode_pipeline.v2_bounded_io import capture
from opencode_pipeline.v2_confinement import classify_name
from opencode_pipeline.v2_output_guard import inspect_export
from opencode_pipeline.v2_pilot_profile import edit_config
from opencode_pipeline.v2_worktree_guard import pack_tree


def test_no_root_option_files():
    assert not [p.name for p in Path(__file__).resolve().parents[1].iterdir() if p.name.startswith('-')]


def test_executable_mode_roundtrip(tmp_path):
    p = tmp_path / 'script'
    p.write_text('safe')
    p.chmod(0o755)
    raw, baseline = pack_tree(tmp_path)
    assert baseline['modes'] == {'script': 0o755}
    assert inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes'])['changed'] == []
    p.chmod(0o644)
    raw, _ = pack_tree(tmp_path)
    report = inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes'])
    assert report['changed'] == ['script'] and report['mode_comparison_proved'] is True
    assert not inspect_export(raw, baseline['manifest'], baseline_modes={})['ok']


@pytest.mark.parametrize('mode', [0o600, 0o666, 0o777, 0o4755])
def test_unsupported_modes(tmp_path, mode):
    p = tmp_path / 'file'
    p.touch()
    p.chmod(mode)
    with pytest.raises(ValueError):
        pack_tree(tmp_path)


@pytest.mark.parametrize('name', ['.kube/config', 'id_ecdsa', '.pgpass', 'x.jks', '.htpasswd',
                                  '.vault-token', '.gnupg/key', 'secrets.json', '_netrc',
                                  '.m2/settings.xml', 'gcloud/credentials.db', '.terraform/x'])
def test_extended_secrets(name):
    assert classify_name(name) == 'exclude'


def test_generated_staging(tmp_path):
    (tmp_path / 'node_modules').mkdir()
    (tmp_path / 'node_modules' / 'x').write_text('excluded')
    (tmp_path / 'app').write_text('keep')
    _, report = pack_tree(tmp_path, exclude_generated=True)
    assert set(report['manifest']) == {'app'}


def test_no_shell_profile():
    cfg = edit_config({'OPENCODE_RUNTIME': 'v2', 'AGENT_PERMISSIONS_ENABLED': 'true',
                       'AGENT_ALLOW_GIT_WRITE': 'false'})
    assert cfg['default_agent'] == ecc_v2.EDIT_ONLY
    assert set(cfg['providers']) == {'pipeline-budget'}
    for rules in (cfg['permissions'], cfg['agents'][ecc_v2.EDIT_ONLY]['permissions']):
        assert not any(r['action'] == 'shell' and r['effect'] == 'allow' for r in rules)
        assert rules[-1]['effect'] == 'deny'
        assert {'read', 'glob', 'grep', 'edit'} <= {r['action'] for r in rules if r['effect'] == 'allow'}
    assert {'action': 'tool.use', 'resource': 'shell:*', 'effect': 'deny'} in cfg['policies']


def test_capture_exact_limit():
    assert capture([sys.executable, '-c', 'print("abcd",end="")'], limit=4, timeout=3) == b'abcd'


def test_capture_overflow():
    with pytest.raises(ValueError, match='export-size'):
        capture([sys.executable, '-c', 'while True: print("x"*4096,flush=True)'], limit=1024, timeout=3)


def test_capture_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        capture([sys.executable, '-c', 'import time; time.sleep(10)'], limit=1024, timeout=0.1)


def test_capture_nonzero():
    with pytest.raises(subprocess.CalledProcessError):
        capture([sys.executable, '-c', 'raise SystemExit(7)'], limit=1024, timeout=3)


def test_native_edit_only():
    from opencode_pipeline.native_v2 import DEVELOPER, native_config

    env = {'OPENCODE_RUNTIME': 'v2', 'AGENT_PERMISSIONS_ENABLED': 'true', 'AGENT_ALLOW_GIT_WRITE': 'false'}
    for phase in ('build-fix', 'review-fix'):
        cfg = native_config(phase, env, edit_only=True)
        rules = cfg['agents'][DEVELOPER]['permissions']
        assert not any(r['action'] == 'shell' and r['effect'] == 'allow' for r in rules)
        assert {'action': 'tool.use', 'resource': 'shell:*', 'effect': 'deny'} in cfg['policies']
    with pytest.raises(ValueError):
        native_config('tdd', env, edit_only=True)


def test_binary_manifest_and_tampering(tmp_path):
    import json

    from scripts.v2_prepare_agent import BINARY, LOCK, sha, verify_context

    # Only an ELF-shaped fixture; this does NOT prove an executable works.
    binary = tmp_path / 'opencode'
    binary.write_bytes(b'\x7fELF\x02\x01' + b'\x00' * 12 + b'\x3e\x00')
    (tmp_path / 'source-manifest.json').write_text(json.dumps({
        'schema': 'v2-binaries/1', 'packages': ['cli-linux-x64-musl'],
        'files': {'package-lock.json': sha(LOCK), BINARY: sha(binary)},
    }))
    result = verify_context(tmp_path)
    assert result['source_binary_matches_manifest'] and not result['package_tarball_integrity_verified']
    binary.write_bytes(b'changed')
    with pytest.raises(ValueError, match='binary-manifest'):
        verify_context(tmp_path)


def test_journal_crash_recovery_and_quota(tmp_path):
    from opencode_pipeline.v2_run_state import MIB, RunJournal, quota_bytes, volume_args

    run = 'a' * 24
    root = tmp_path / 'journal'
    assert quota_bytes(MIB) == 66 * MIB
    assert f'o=size={66*MIB},uid=1000,gid=1000,mode=0700,nosuid,nodev' in volume_args(run, MIB)
    with RunJournal(root, run) as journal:
        assert not journal.removal_allowed()
        with pytest.raises(ValueError):
            journal.transition('REMOVED')
        with pytest.raises(BlockingIOError):
            RunJournal(root, run, resume=True)
    for state in ('LOADED', 'RUNNING', 'EXITED', 'EXPORTING'):
        with RunJournal(root, run, resume=True) as journal:
            journal.transition(state)
            assert not journal.removal_allowed()
    with RunJournal(root, run, resume=True) as journal:
        with pytest.raises(ValueError, match='evidence'):
            journal.transition('VERIFIED')
        journal.transition('VERIFIED', evidence_sha256='b'*64)
        assert journal.removal_allowed()
        journal.transition('REMOVED')
        assert not journal.removal_allowed()


def test_edit_request_does_not_ask_for_shell():
    from opencode_pipeline.native_v2 import DEVELOPER, prepare_native

    env = {'OPENCODE_RUNTIME': 'v2', 'AGENT_PERMISSIONS_ENABLED': 'true', 'AGENT_ALLOW_GIT_WRITE': 'false'}
    result = prepare_native('build-fix', 'fix fixture', env, edit_only=True)
    assert result.child == DEVELOPER
    assert 'Ne lance aucune commande' in result.argv[-1]


def test_export_overflow_cleans_named_container(monkeypatch):
    from scripts import v2_confined_run as runner

    calls = []
    monkeypatch.setattr(runner, 'docker', lambda *args, **kwargs: calls.append(args))

    def overflow(*args, **kwargs):
        raise ValueError('export-size')

    monkeypatch.setattr(runner, 'capture', overflow)
    with pytest.raises(ValueError, match='export-size'):
        runner.docker_export('--entrypoint', 'python3', 'sha256:' + 'a'*64, '-c', runner.EXPORT)
    assert calls[0][:2] == ('create', '--name')
    assert calls[-1] == ('rm', '-f', calls[0][2])
