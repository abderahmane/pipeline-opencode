"""Host-side tests of the new synthetic controller; no OpenCode or Docker."""
import json
import shutil

import pytest

import native_smoke as smoke


@pytest.fixture
def joint(tmp_path):
    if not shutil.which('npm') or not shutil.which('git'):
        pytest.skip('native npm and git required for controller test')
    root = tmp_path.resolve()
    (root/'example.js').write_bytes(smoke.JOINT_BEFORE)
    (root/'fixture-test.js').write_text(smoke.JOINT_TEST)
    (root/'package.json').write_text(json.dumps({'name':'ecc-fixture','scripts':{'test':'node fixture-test.js'}}))
    j = smoke.JointWorkflow(root)
    j.initialize()
    return j


def wait_child(joint, name, monkeypatch):
    child = 'session-' + name
    joint.child(name, child)
    monkeypatch.setattr(smoke, 'read_events', lambda: [{'event':'command-child-waited','name':name,'childID':child}])
    joint.replayed({'name':'ecc-command-probe','arguments':{'name':name}}, {name:{'sessionID':child}})


def edit(joint, data):
    (joint.root/'example.js').write_bytes(data)
    joint.replayed({'name':'edit','arguments':{'newString':data.decode().strip()}}, {})


def test_joint_actual_npm_and_git(joint, monkeypatch, capsys):
    wait_child(joint, 'plan', monkeypatch)
    edit(joint, smoke.JOINT_INTERMEDIATE)
    wait_child(joint, 'tdd', monkeypatch)
    wait_child(joint, 'build-fix', monkeypatch)
    edit(joint, smoke.JOINT_AFTER)
    wait_child(joint, 'code-review', monkeypatch)
    wait_child(joint, 'security', monkeypatch)
    assert joint.codes == [1, 1, 0]
    assert joint.finish(False) is False and joint.commit_after is None
    assert joint.finish(True) is True
    assert joint.git('show','HEAD:example.js') == smoke.JOINT_AFTER
    assert joint.git('rev-parse','HEAD^').decode().strip() == joint.before
    assert 'R110_EVENT {"event": "COMMIT"}' in capsys.readouterr().out


def test_joint_refuses_early_edit(joint):
    with pytest.raises(ValueError, match='unexpected edit transition'):
        edit(joint, smoke.JOINT_INTERMEDIATE)
    assert joint.commit_after is None


def test_joint_refuses_changed_test(joint, monkeypatch):
    wait_child(joint, 'plan', monkeypatch)
    (joint.root/'fixture-test.js').write_text('process.exit(0)')
    with pytest.raises(ValueError, match='unexpected change'):
        edit(joint, smoke.JOINT_INTERMEDIATE)
    assert joint.codes == [1]


def test_joint_refuses_wrong_child(joint, monkeypatch):
    joint.child('plan', 'expected')
    monkeypatch.setattr(smoke, 'read_events', lambda: [{'event':'command-child-waited','name':'plan','childID':'different'}])
    with pytest.raises(ValueError, match='child correlation'):
        joint.replayed({'name':'ecc-command-probe','arguments':{'name':'plan'}}, {'plan':{'sessionID':'expected'}})
    assert not joint.waited


def test_joint_refuses_untracked_file(joint, monkeypatch):
    wait_child(joint, 'plan', monkeypatch)
    (joint.root/'unexpected.txt').write_text('unexpected')
    with pytest.raises(ValueError, match='unexpected change'):
        edit(joint, smoke.JOINT_INTERMEDIATE)


def test_joint_refuses_wrong_phase(joint, monkeypatch):
    with pytest.raises(ValueError, match='child phase'):
        wait_child(joint, 'security', monkeypatch)


def test_joint_observer_requires_correlated_replay():
    class Observer:
        def __init__(self):
            self.rows = []
        def replayed(self, row, observations):
            self.rows.append(row)
    observer = Observer()
    fixture = smoke.Fixture([('changed-files', {}, 'example.js')], observer=observer)
    tools = [{'function':{'name':'changed-files'}}]
    request = {'model':'probe','messages':[],'tools':tools}
    call = json.loads(fixture.reply(request))['choices'][0]['message']['tool_calls'][0]
    assert observer.rows == []
    request['messages'] = [{'role':'assistant','tool_calls':[call]}, {'role':'tool','tool_call_id':call['id'],'content':'example.js'}]
    fixture.reply(request)
    fixture.reply(request)
    assert len(observer.rows) == 1
