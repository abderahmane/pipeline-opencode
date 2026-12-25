"""Regression of actual shell gate, retry budgets and safe result protocol."""
import json
import subprocess
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from opencode_pipeline import v2_phase_services as services
from opencode_pipeline import v2_real_publish as publish
from opencode_pipeline.operational_limits import parse
from opencode_pipeline.v2_direct_sessions import NATIVE_WAIT
from opencode_pipeline.v2_failure_detail import (
    agent_output_diagnostic,
    safe_diagnostics,
)
from scripts import v2_actions_node_deps as npm


@pytest.mark.parametrize('mode,limit,expected,preflights,runs', [
    ('success', 3, 0, 1, 1),
    ('flaky', 3, 0, 2, 1),
    ('flaky', 1, 70, 1, 0),
    ('always-fail', 3, 70, 3, 0),
    ('denied', 3, 70, 1, 0),
    ('missing', 3, 70, 1, 0),
    ('invalid', 3, 70, 1, 0),
    ('config', 3, 70, 1, 0),
    ('task-fail', 3, 70, 1, 1),
])
def test_native_preflight_real_shell(tmp_path, mode, limit, expected, preflights, runs):
    # Execute the actual production launcher fragment with a fake CLI only;
    # no inference, Docker, system path writes or real credentials.
    fake = tmp_path / 'opencode'
    fake.write_text(r'''#!/bin/sh
set -eu
if [ "$1" = api ]; then
    echo preflight >> "$TEST_ROOT/trace"
    count=$(grep -c preflight "$TEST_ROOT/trace")
    [ "$PIPELINE_NATIVE_PREFLIGHT" = 1 ]
    proof="$TEST_ROOT/r1221-native-http.jsonl"
    case "$TEST_MODE" in
        flaky) if [ "$count" = 1 ]; then echo 'fetch failed private-token' >&2; exit 23; fi ;;
        always-fail) echo 'fetch failed private-token' >&2; exit 23 ;;
        denied) printf '%s\n' '{"event":"denied","reason":"native-guard-setup"}' > "$proof"; exit 70 ;;
        config) echo 'invalid configuration private-token' >&2; exit 12 ;;
        missing) exit 0 ;;
        invalid) printf '%s\n' '{"event":"setup"}' '{"event":"request"}' > "$proof"; exit 0 ;;
    esac
    printf '%s\n' '{"event":"setup"}' > "$proof"
    exit 0
fi
[ "$1" = run ]
[ -z "${PIPELINE_NATIVE_PREFLIGHT:-}" ]
[ ! -e "$TEST_ROOT/r1221-native-http.jsonl" ]
echo run >> "$TEST_ROOT/trace"
if [ "$TEST_MODE" = task-fail ]; then exit 70; fi
''')
    fake.chmod(0o700)
    (tmp_path/'r10-release').touch()
    import os
    command = NATIVE_WAIT.replace('/tmp/', str(tmp_path)+'/').replace('/home/agent/', str(tmp_path)+'/home/')
    command = command.replace('/usr/local/bin/opencode', str(fake))
    result = subprocess.run(['/bin/sh','-c',command,'test','cfg','task','planner','opencode/big-pickle'],
                            env=dict(os.environ, TEST_ROOT=str(tmp_path), TEST_MODE=mode,
                                     PIPELINE_NATIVE_PREFLIGHT_ATTEMPTS=str(limit), PIPELINE_NATIVE_PREFLIGHT_RETRY_DELAY='0'),
                            capture_output=True, timeout=5)
    assert result.returncode == expected
    trace = (tmp_path/'trace').read_text().splitlines()
    assert trace.count('preflight') == preflights
    assert trace.count('run') == runs
    assert b'private-token' not in result.stderr + result.stdout
    if runs:
        assert (tmp_path/'r1221-preflight-attempt').read_text() == str(preflights)
    if mode == 'flaky':
        detail = safe_diagnostics({'agent':agent_output_diagnostic(result.stderr)})['agent']
        assert detail['preflight_exit_code'] == 23
        assert 'native-preflight-network' in detail['categories']


@pytest.mark.parametrize('key,value', [('v2_native_provider.preflight_attempts',6),
                                    ('v2_actions_node_deps.download_attempts',11)])
def test_retry_limits_have_outer_ceiling(key,value):
    with pytest.raises(ValueError, match='absolute-operational-limit'):
        parse(json.dumps({key:value}))


class Response(BytesIO):
    status = 200


@pytest.mark.parametrize('method,attempts', [('GET',2),('POST',1),('PUT',1)])
def test_gitlab_only_get_is_replayed(monkeypatch,capsys,method,attempts):
    api = publish.GitLab('https://gitlab.example','private-token')
    seen=[]
    sleeps=[]
    def open_request(req, timeout):
        seen.append(req.get_method())
        if len(seen)==1:
            raise HTTPError(req.full_url,502,'private-token',{'Retry-After':'7'},None)
        return Response(b'{"ok":true}')
    monkeypatch.setattr(api._opener,'open',open_request)
    monkeypatch.setattr(publish.time,'sleep',sleeps.append)
    if method=='GET':
        assert api.request('projects/1',method=method)=={'ok':True}
        assert sleeps==[7]
    else:
        with pytest.raises(ValueError,match='real-gitlab-http-502'):
            api.request('projects/1',{},method=method)
        assert not sleeps
    assert seen==[method]*attempts
    captured=capsys.readouterr()
    assert captured.out=='' and 'private-token' not in captured.err


def test_npm_retry_and_integrity_fail_closed(monkeypatch,tmp_path,capsys):
    seen=[]
    monkeypatch.setattr(npm.time,'sleep',lambda _:None)
    def download(*args):
        seen.append(1)
        if len(seen)==1:
            raise URLError(TimeoutError('private-token'))
        return 7
    monkeypatch.setattr(npm,'_download_once',download)
    assert npm.download('url','sha',tmp_path/'pkg',100)==7
    assert len(seen)==2
    captured=capsys.readouterr()
    assert captured.out=='' and 'TimeoutError' in captured.err and 'private-token' not in captured.err
    def invalid(*args):
        seen.append(1)
        raise ValueError('npm-tarball-integrity-mismatch')
    monkeypatch.setattr(npm,'_download_once',invalid)
    with pytest.raises(ValueError,match='integrity-mismatch'):
        npm.download('url','sha',tmp_path/'pkg',100)
    assert len(seen)==3


@pytest.mark.parametrize('kind,response,status,reason', [
    ('design_plan','','UNAVAILABLE','design-plan-unavailable'),
    ('design_plan','DECISION_REQUIRED','COMPLETED','design-decision-required'),
    ('design_review','','UNAVAILABLE','design-review-unavailable'),
    ('design_review','malformed','COMPLETED','design-review-invalid'),
])
def test_preplan_errors_are_not_approval(monkeypatch,tmp_path,kind,response,status,reason):
    s=services.Services(tmp_path,{},Path('seccomp'),Path('scanner'),'a'*64,{},'net','key',Path('ecc'),
                        {'design':True},None,{'iid':159,'project':'example/app'},'opencode/big-pickle')
    def call_row(raw,current,prompt,**kw):
        if current==kind:
            return {'kind':current,'status':status,'text':response}
        return {'kind':current,'status':'COMPLETED','text':'PLAN_DEBUT\nA valid implementation plan for this repository.\nPLAN_FIN'}
    monkeypatch.setattr(s,'call_row',call_row)
    assert not s.preplan(b'baseline','task')
    assert s.decision_required and s.preplan_block_reason==reason
