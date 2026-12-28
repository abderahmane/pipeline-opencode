"""Run the production shell launcher against a fake CLI; no Docker or provider."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from opencode_pipeline.operational_limits import parse
from opencode_pipeline.v2_command_api import (
    CONTROLLER_TASK,
    RESULT,
    launcher,
    register_task,
)
from opencode_pipeline.v2_failure_detail import (
    agent_output_diagnostic,
    safe_diagnostics,
)

FAKE = r'''#!/bin/sh
set -eu
trace="$ROOT/trace"
proof="$ROOT/r1221-native-http.jsonl"
arm="$ROOT/r1221-native-armed"
if [ "$1" = serve ]; then
    [ "${PIPELINE_NATIVE_REQUIRE_ARM:-}" = 1 ]
    echo serve >> "$trace"
    if [ "$MODE" = dead ]; then echo 'models.opencode.ai timeout private-example'; exit 15; fi
    trap 'exit 0' TERM INT
    while :; do sleep 0.1; done
fi
[ "$1" = api ]; [ "$2" = --server ]
while ! grep -q '^serve$' "$trace" 2>/dev/null; do sleep 0.05; done
if [ "$4" = GET ] && [ "$5" = /api/model ]; then
    echo metadata >> "$trace"
    [ ! -e "$arm" ]
    case "$MODE" in
      missing) exit 0 ;;
      deny) printf '%s\n' '{"event":"denied","reason":"native-guard-setup"}' > "$proof"; exit 0 ;;
      catalog-fail) echo 'models.opencode.ai HTTP 403 private-example' >&2; exit 1 ;;
      transient) if [ "$(grep -c '^metadata$' "$trace")" = 1 ]; then exit 1; fi ;;
    esac
    printf '%s\n' '{"event":"setup"}' > "$proof"
    exit 0
fi
[ "$(cat "$arm")" = ready ]
[ "$(cat "$proof")" = '{"event":"setup"}' ]
case "$4" in
  session.create) echo create >> "$trace"; printf '%s' '{"id":"ses_probe"}' ;;
  session.switchAgent|session.switchModel) echo "$4" >> "$trace" ;;
  session.command)
      echo command >> "$trace"
      printf '%s' "$8" > "$ROOT/command-data"
      if [ "$MODE" = task-fail ]; then exit 55; fi ;;
  POST) echo wait >> "$trace" ;;
  GET) echo result >> "$trace"; printf '%s' '{"data":[]}' ;;
  *) exit 99 ;;
esac
'''


class NativeSharedServerTests(unittest.TestCase):
    def run_case(self, mode: str, *, seconds: int = 3, command: str = 'plan', agent: str = 'planner') -> tuple[int, list[str], bytes, bytes, bool]:
        with tempfile.TemporaryDirectory(prefix='v2-test-gate-') as d:
            root = Path(d)
            fake = root / 'opencode'
            fake.write_text(FAKE)
            fake.chmod(0o700)
            if mode == 'stale':
                (root / 'r1221-native-http.jsonl').write_text('{"event":"setup"}\n')
            with patch.dict(os.environ, {'OPENCODE_LIMITS_JSON': json.dumps({
                'v2_native_provider.command_ready_seconds': seconds})}):
                prompt = """synthetic 'quoted' "value" $ARGUMENTS; $(false)\nsecond line"""
                cmd = launcher(prompt, agent, 'opencode/big-pickle', command, native_guard_gate=True)
            self.assertNotIn('--standalone', cmd)
            self.assertEqual(cmd.count('opencode serve'), 1)
            cmd = cmd.replace('/tmp/', d + '/').replace('/usr/local/bin/opencode', str(fake))
            subprocess.run(['sh', '-n'], input=cmd, text=True, check=True)
            run = subprocess.run(['sh', '-c', cmd], env=dict(os.environ, ROOT=d, MODE=mode),
                                 capture_output=True, timeout=15)
            path = root / 'trace'
            trace = path.read_text().splitlines() if path.exists() else []
            armed = (root / 'r1221-native-armed').exists()
            if armed:
                self.assertEqual((root / 'r1221-preflight-attempt').read_text(), '1')
            if 'command' in trace:
                self.assertEqual(json.loads((root / 'command-data').read_text()),
                                 {'name': command, 'text': prompt})
            return run.returncode, trace, run.stdout, run.stderr, armed

    def test_success_one_server_one_command(self):
        rc, trace, _, _, armed = self.run_case('success')
        self.assertEqual(rc, 0)
        self.assertTrue(armed)
        self.assertEqual(trace, ['serve','metadata','create','session.switchAgent',
                                 'session.switchModel','command','wait','result'])

    def test_retry_only_metadata_in_same_server(self):
        rc, trace, _, _, armed = self.run_case('transient')
        self.assertEqual(rc, 0)
        self.assertTrue(armed)
        self.assertEqual(trace.count('serve'), 1)
        self.assertEqual(trace.count('metadata'), 2)
        self.assertEqual(trace.count('command'), 1)

    def test_absent_denied_stale_and_catalog_error_fail_closed(self):
        for mode in ('missing', 'deny', 'stale', 'dead', 'catalog-fail'):
            with self.subTest(mode=mode):
                rc, trace, out, err, armed = self.run_case(mode, seconds=2)
                self.assertEqual(rc, 70, (mode, trace, err))
                self.assertFalse(armed)
                self.assertNotIn('create', trace)
                self.assertNotIn('command', trace)
                self.assertNotIn(b'private-example', out+err)
                if mode == 'catalog-fail':
                    detail = safe_diagnostics({'agent':agent_output_diagnostic(err)})['agent']
                    self.assertIn('native-preflight-catalog', detail['categories'])
                    self.assertIn('native-preflight-auth', detail['categories'])

    def test_command_failure_never_replayed(self):
        rc, trace, _, _, armed = self.run_case('task-fail')
        self.assertEqual(rc, 55)
        self.assertTrue(armed)
        self.assertEqual(trace.count('command'), 1)
        self.assertNotIn('wait', trace)

    def test_legacy_or_external_launcher_unchanged(self):
        cmd = launcher('synthetic', 'pipeline-orchestrator', 'pipeline-budget/orchestrator', 'plan')
        self.assertNotIn('PIPELINE_NATIVE_REQUIRE_ARM', cmd)
        self.assertIn('for i in $(seq 1 40)', cmd)
        self.assertIn('api session.command', cmd)
        self.assertEqual(parse('{"v2_native_provider.command_startup_mode":1}')['v2_native_provider.command_startup_mode'], 1)
        with self.assertRaises(ValueError):
            parse('{"v2_native_provider.command_startup_mode":3}')

    @unittest.skipUnless(importlib.util.find_spec('requests'), 'Runtime dependencies unavailable')
    def test_production_dispatcher_modes(self):
        from opencode_pipeline.v2_direct_sessions import agent_snapshot

        class Captured(Exception):
            pass

        class Volume:
            name = 'synthetic'
            launcher = ''

            def create(self, *args, **kwargs):
                self.launcher = args[5][1]
                raise Captured()

        for mode in (1, 2):
            with self.subTest(mode=mode):
                volume = Volume()
                cfg = json.dumps({'plugins': [], 'policies': [], 'commands': {'plan': {}}})
                with patch.dict(os.environ, {'OPENCODE_LIMITS_JSON': json.dumps({
                    'v2_native_provider.command_startup_mode': mode})}):
                    with self.assertRaises(Captured):
                        agent_snapshot(volume, 'image', 'network', cfg, 'synthetic', 'dummy', 180, (),
                                       agent='planner', role='auditor', model='opencode/big-pickle',
                                       native_calls=20, native_evidence={}, native_command='plan')
                self.assertEqual('api --standalone GET /api/model' in volume.launcher, mode == 1)
                self.assertEqual('export PIPELINE_NATIVE_REQUIRE_ARM=1' in volume.launcher, mode == 2)
                self.assertEqual(volume.launcher.count('opencode serve'), 1)
                subprocess.run(['sh', '-n'], input=volume.launcher, text=True, check=True)

    def test_plain_task_metadata_retries_before_one_submission(self):
        rc, trace, _, _, armed = self.run_case('transient', command=CONTROLLER_TASK, agent='pipeline-edit')
        self.assertEqual(rc, 0)
        self.assertTrue(armed)
        self.assertEqual(trace.count('serve'), 1)
        self.assertEqual(trace.count('metadata'), 2)
        self.assertEqual(trace.count('command'), 1)
        self.assertLess(trace.index('metadata'), trace.index('create'))

    def test_plain_task_no_replay_after_submission(self):
        rc, trace, _, _, armed = self.run_case('task-fail', command=CONTROLLER_TASK, agent='pipeline-edit')
        self.assertEqual(rc, 55)
        self.assertTrue(armed)
        self.assertEqual(trace.count('serve'), 1)
        self.assertEqual(trace.count('command'), 1)

    @unittest.skipUnless(importlib.util.find_spec('requests'), 'Runtime dependencies unavailable')
    def test_plain_tasks_use_real_profiles_and_preserve_authority(self):
        from opencode_pipeline.v2_direct_sessions import agent_snapshot
        from opencode_pipeline.v2_ecc_commands import names
        from opencode_pipeline.v2_ecc_hooks import configure as hooks
        from opencode_pipeline.v2_native_provider import config, configure
        from opencode_pipeline.v2_review_reports import review_config

        class Captured(Exception):
            pass

        class Volume:
            name = 'synthetic'

            def create(self, *args, **kwargs):
                self.argv = args[5]
                raise Captured()

        self.assertNotIn(CONTROLLER_TASK, names())
        model = 'opencode/big-pickle'
        profiles = [('pipeline-edit', 'developer', config(model, (), 12, 180), {}),
                    ('planner', 'auditor', review_config(model, 'planner', 'Synthetic review', 12, 180), None)]
        for agent, role, cfg, observation in profiles:
            for mode in (1, 2):
                with self.subTest(agent=agent, mode=mode):
                    volume = Volume()
                    expected = json.loads(configure(hooks(cfg, native=True) if observation is not None else cfg))
                    with patch.dict(os.environ, {'OPENCODE_LIMITS_JSON': json.dumps({
                        'v2_native_provider.command_startup_mode': mode})}):
                        with self.assertRaises(Captured):
                            agent_snapshot(volume, 'image', 'network', cfg, 'synthetic', 'dummy', 180, (),
                                           agent=agent, role=role, model=model, native_calls=12,
                                           native_evidence={}, ecc_observation=observation)
                    shell, actual = volume.argv[1], json.loads(volume.argv[3])
                    self.assertEqual('api --standalone GET /api/model' in shell, mode == 1)
                    self.assertEqual('export PIPELINE_NATIVE_REQUIRE_ARM=1' in shell, mode == 2)
                    self.assertEqual(shell.count('opencode serve'), int(mode == 2))
                    if mode == 2:
                        self.assertEqual(actual.pop('commands'), {CONTROLLER_TASK: {
                            'description': 'Controller task', 'template': '$ARGUMENTS', 'agent': agent}})
                        self.assertEqual(volume.argv[-1], CONTROLLER_TASK)
                    self.assertEqual(actual, expected)
                    subprocess.run(['sh', '-n'], input=shell, text=True, check=True)

    def test_plain_command_rejects_conflicts_and_wrong_role(self):
        cfg = {'default_agent': 'pipeline-edit', 'agents': {'pipeline-edit': {}}}
        with self.assertRaisesRegex(ValueError, 'native-task-agent-profile'):
            register_task(json.dumps(cfg), 'planner')
        cfg['commands'] = {CONTROLLER_TASK: {'template': 'unsafe'}}
        with self.assertRaisesRegex(ValueError, 'native-task-command-conflict'):
            register_task(json.dumps(cfg), 'pipeline-edit')

    @unittest.skipUnless(importlib.util.find_spec('requests'), 'Runtime dependencies unavailable')
    def test_plain_task_final_result_is_read_from_same_session(self):
        from opencode_pipeline.v2_direct_sessions import agent_snapshot
        from opencode_pipeline.v2_native_provider import EVENTS, config

        class Docker:
            def __init__(self):
                self.release = threading.Event()
                self.calls = []

            def result(self, *args, **kwargs):
                if args[0] == 'start':
                    if not self.release.wait(5):
                        raise RuntimeError('test-release-timeout')
                    return 0, b''
                if args[-1] == '/tmp/r10-cli-exit':
                    return 0, b'0'
                raise AssertionError(args)

            def command(self, *args, **kwargs):
                self.calls.append(args[-1])
                if args[-1] == EVENTS:
                    return b'{"event":"setup"}\n{"event":"request"}\n{"event":"response","status":200}\n'
                if args[-1] == '/tmp/r1221-preflight-attempt':
                    return b'1'
                if args[-1] == RESULT:
                    return json.dumps({'data': [
                        {'type': 'idle', 'outcome': 'succeeded'},
                        {'type': 'assistant', 'agent': 'pipeline-edit', 'finish': 'stop',
                         'model': {'providerID': 'opencode', 'id': 'big-pickle'},
                         'content': [{'type': 'text', 'text': 'Synthetic completion'}]},
                    ]}).encode()
                if args[-1] == '/tmp/r10-release':
                    self.release.set()
                    return b''
                raise AssertionError(args)

            def stopped(self, name):
                return 0

            def remove(self, name):
                self.release.set()

        class Volume:
            name = 'synthetic'
            docker = Docker()

            def create(self, *args, **kwargs):
                self.argv = args[5]

        volume = Volume()
        model = 'opencode/big-pickle'
        evidence = {}
        with patch.dict(os.environ, {'OPENCODE_LIMITS_JSON': '{"v2_native_provider.command_startup_mode":2}'}):
            rc, output, snapshot = agent_snapshot(volume, 'image', 'network', config(model, (), 12, 180),
                                                   'synthetic', 'dummy', 180, (), model=model,
                                                   native_calls=12, native_evidence=evidence)
            with self.assertRaisesRegex(ValueError, 'ecc-native-command-not-registered'):
                agent_snapshot(volume, 'image', 'network', config(model, (), 12, 180),
                               'synthetic', 'dummy', 180, (), model=model, native_calls=12,
                               native_evidence={}, native_command=CONTROLLER_TASK)
        self.assertEqual(rc, 0)
        self.assertEqual(snapshot, b'')
        self.assertEqual(json.loads(output)['part']['text'], 'Synthetic completion')
        self.assertEqual(evidence['requests'], 1)
        self.assertEqual(evidence['successful'], 1)
        self.assertEqual(volume.docker.calls.count(RESULT), 1)

    @unittest.skipUnless(shutil.which('node'), 'Node unavailable')
    def test_javascript_guard_disarmed_and_armed(self):
        source = Path(__file__).resolve().parents[1] / 'scripts/ecc_v2_port/native_guard.mjs'
        script = r"""
import assert from 'node:assert/strict';
import {install} from SOURCE;
const model={providerID:'opencode',id:'big-pickle',cost:[{input:0,output:0,cache:{read:0,write:0}}]};
const hooks={}, events=[];
let armed=false;
const ctx={model:{transform:async f=>f({list:()=>[model],remove(){},default:{set(){}}})},
 session:{hook:async(n,f)=>{hooks[n]=f}},tool:{hook:async()=>{}}};
await install(ctx,e=>events.push(e),{provider:'opencode',id:'big-pickle',calls:1,seconds:60,key:'synthetic',armed:()=>armed});
const request=()=>({model,request:new Request('https://opencode.ai/inference/openai/v1/chat/completions',{method:'POST',body:'{"model":"big-pickle"}'})});
await assert.rejects(hooks['http.request'](request()),/native-request-refused/);
assert.equal(events.filter(e=>e.event==='request').length,0);
armed=true;
await hooks['http.request'](request());
await assert.rejects(hooks['http.request'](request()),/native-budget-exhausted/);
assert.equal(events.filter(e=>e.event==='request').length,1);
""".replace('SOURCE', json.dumps(source.as_uri()))
        result = subprocess.run(['node','--input-type=module','-e',script], capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
