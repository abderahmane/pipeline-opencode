"""Test profile selection and confinement wiring, no Docker/network."""
import json

import pytest

from opencode_pipeline import v2_test_profiles as p
from opencode_pipeline import v2_test_sandbox as sandbox
from opencode_pipeline.v2_run_state import RunJournal
from scripts import v2_actions_notify as notify

CASES = [
    ('python-unittest', {'tests/test_app.py'}, None),
    ('python-pytest', {'test_app.py'}, 'python3'),
    ('node-native', {'app.test.mjs'}, 'node'),
    ('node', {'package.json', 'tests/app.test.js'}, 'npm'),
    ('angular', {'package.json', 'angular.json', 'src/app.spec.ts'}, 'npm'),
    ('spring', {'pom.xml', 'src/test/java/FooTest.java'}, 'mvn'),
    ('gradle', {'build.gradle.kts', 'src/test/kotlin/FooTest.kt'}, 'gradle'),
    ('flutter', {'pubspec.yaml', 'test/app_test.dart'}, 'flutter'),
    ('php', {'composer.json', 'tests/TestApp.php'}, 'phpunit'),
    ('dotnet', {'app.csproj', 'tests/Tests.cs'}, 'dotnet'),
    ('go', {'go.mod', 'app_test.go'}, 'go'),
    ('rust', {'Cargo.toml', 'Cargo.lock'}, 'cargo'),
    ('ruby', {'Gemfile', 'spec/app_spec.rb'}, 'bundle'),
    ('docs', {'docs/guide.md'}, 'python3'),
]


@pytest.mark.parametrize('profile,files,entry', CASES)
def test_fixed_commands(profile, files, entry):
    commands = p.plan(profile, files)
    assert (commands[0][0] if commands else None) == entry
    assert all(isinstance(c, tuple) and c[0] not in ('sh', 'bash', 'curl', 'wget', 'pip') for c in commands)
    with pytest.raises(ValueError, match='target-has-no-required-test-profile-files'):
        p.plan(profile, {'app.bin'})


@pytest.mark.parametrize('repo,profile', [('python','python-pytest'), ('node','node-native'), ('angular','angular')])
def test_select_profile(repo, profile):
    assert p.select_profile(repo, profile) == profile


@pytest.mark.parametrize('repo,profile', [('python','node'), ('node','python-pytest'), ('angular','arbitrary shell'), ('unknown',None)])
def test_invalid_profile(repo, profile):
    with pytest.raises(ValueError):
        p.select_profile(repo, profile)


@pytest.mark.parametrize('name', ['src/test/java/Calc.java', 'app.spec.ts', 'app.test.mjs', 'test/app.py', 'test_root.py',
                                  'conftest.py', 'package.json', 'pom.xml', 'go.mod', 'Cargo.toml', 'build.gradle.kts',
                                  'setup.py', 'app.csproj', 'src/FooTest.java', '.github/workflows/ci.yml'])
def test_protected_path(name):
    assert p.protected_edit(name)


@pytest.mark.parametrize('name', ['app.py', 'src/app.ts', 'lib/main.dart', 'src/main/java/Calc.java', 'src/lib.rs'])
def test_normal_source_path(name):
    assert not p.protected_edit(name)


@pytest.mark.parametrize('probe_only', [False, True])
def test_sandbox_uses_admitted_test_image_and_none_network(tmp_path, monkeypatch, probe_only):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'app.test.mjs').write_text('import test from "node:test"; test("ok",()=>{});')
    monkeypatch.setattr(sandbox, 'scan_archive', lambda *a: {'status':'PASS'})
    monkeypatch.setattr(sandbox, 'scan_output', lambda *a: None)
    calls = []
    class Volume:
        def __init__(self, docker, journal, helper, seccomp, raw):
            self.raw, self.journal = raw, journal
            self.journal.transition('LOADED')
        def run(self, suffix, image, role, network, entry, argv, **kwargs):
            calls.append((image, role, network, entry, argv))
            assert kwargs['dependencies'] is None
            return 0, b''
        def export(self):
            return self.raw
        def remove_verified(self):
            self.journal.transition('REMOVED')
    monkeypatch.setattr(sandbox, 'WorkVolume', Volume)
    rid = 'a' * 24
    with RunJournal(tmp_path / 'journal', rid) as journal:
        result = sandbox.run_tests_v2(source, 'node-native', 30, docker=object(),
                                      images={'test':{'image_id':'admitted-test'}, 'helper':{'image_id':'admitted-helper'}},
                                      seccomp=tmp_path/'seccomp', scanner=tmp_path/'scanner', scanner_sha='a'*64,
                                      journal=journal, probe_only=probe_only)
        assert journal.row['state'] == 'REMOVED'
    assert result.exit_code == 0
    image, role, network, entry, argv = calls[0]
    assert (image, role, network, entry) == ('admitted-test', 'test', 'none', 'python3')
    assert json.loads(argv[3]) == [['node', '--test', '/work/app.test.mjs']]
    assert argv[4] == ('probe' if probe_only else 'test')


def test_notification_never_sends_task_or_secret(monkeypatch):
    env = {'GITHUB_REPOSITORY': 'org/project', 'GITHUB_RUN_ID': '123', 'JOB_STATUS': 'success',
           'TELEGRAM_BOT_TOKEN': 'secret-token', 'TELEGRAM_CHAT_ID': '123', 'ISSUE_INPUT': 'PRIVATE PROMPT'}
    monkeypatch.setattr(notify.os, 'environ', env)
    calls = []
    class Client:
        def __init__(self, *a, **kw):
            pass
        def send_message(self, chat_id, text, **kw):
            calls.append(text)
    monkeypatch.setattr(notify, 'TelegramClient', Client)
    monkeypatch.setattr(notify, 'NotificationFanout', Client)
    assert notify.main() == 0
    assert calls == ['OpenCode V2 — GitHub Actions\nStatut : success\nhttps://github.com/org/project/actions/runs/123']


def test_docs_cannot_edit_code():
    p.validate_profile_scope('docs', ('README.md', 'docs/a.rst'))
    with pytest.raises(ValueError, match='docs-profile-text-files-only'):
        p.validate_profile_scope('docs', ('app.py',))


def test_unittest_new_file_must_be_discovered(tmp_path):
    import subprocess
    import sys
    tests = tmp_path / 'tests'
    tests.mkdir()
    (tests/'test_original.py').write_text('import unittest\nclass Original(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n')
    added = tests/'test_new.py'
    added.write_text('def test_only_pytest(): assert True\n')
    program = sandbox.PYTHON_TEST_NEW.replace('/work', str(tmp_path))
    args = [sys.executable, '-I', '-c', program, json.dumps([str(added)])]
    assert subprocess.run(args, capture_output=True).returncode == 125
    added.write_text('import unittest\nclass New(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n')
    assert subprocess.run(args, capture_output=True).returncode == 0


@pytest.mark.parametrize('timeout, valid', [(1, True), (300, True), (0, False),
                                           (301, False), (True, False), (1.5, False)])
def test_timeout_boundary(timeout, valid):
    assert sandbox.valid_test_timeout(timeout) is valid


@pytest.mark.parametrize('timeout', [0, 301, 480, True])
def test_sandbox_refuses_timeout_before_io(tmp_path, monkeypatch, timeout):
    monkeypatch.setattr(sandbox, 'pack_tree', lambda *a, **kw: pytest.fail('unexpected filesystem access'))
    result = sandbox.run_tests_v2(tmp_path/'absent', 'node', timeout, docker=object(),
                                  images={}, seccomp=tmp_path/'seccomp', scanner=tmp_path/'scanner',
                                  scanner_sha='a'*64, journal=None)
    assert result.exit_code == 125 and result.stderr == 'invalid-test-timeout'
