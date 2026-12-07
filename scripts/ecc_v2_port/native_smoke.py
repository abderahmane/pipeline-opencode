"""Real OpenCode offline exercise; fixture provider never contacts a model service."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from workflows import migration, PRIORITY
from catalog import catalog

ROOT = Path('/tmp/ecc-v2-work')
CONFIG = Path('/tmp/ecc-v2-config')
EXE = '/opt/opencode-v2-ecc-probe'
EVENTS = Path('/tmp/ecc-v2-events.ndjson')
TOKEN = 'ecc-offline-fixture-not-a-secret'
# Fixed data only. No project supplied by the operator, no real credentials.
CASES = [
    ('edit', {'path': str(ROOT/'example.js'), 'oldString': 'const answer = 1;',
              'newString': 'const answer = 2; console.log(answer);'}, None),
    ('changed-files', {'format': 'json'}, 'example.js'),
    ('run-tests', {}, 'npm run test'),
    ('check-coverage', {'threshold': 80}, '"passed":true'),
    ('dependency-analyzer', {}, 'fixture-dependency'),
    ('format-code', {'filePath': 'example.js'}, 'prettier'),
    ('lint-check', {}, 'eslint'),
    ('git-summary', {'includeDiff': False}, 'fixture commit'),
    ('security-audit', {'type': 'code'}, 'Code Security'),
    ('shell', {'command': 'printf %s "$ECC_VERSION"', 'workdir': str(ROOT)}, '2.2.3'),
]


def completion(stream, text='', call=None):
    common = {'id': 'ecc-fixture', 'created': 1, 'model': 'probe'}
    message = {'role': 'assistant', 'content': text if call is None else None}
    reason = 'stop'
    if call is not None:
        message['tool_calls'] = [call]
        reason = 'tool_calls'
    usage = {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2}
    if not stream:
        return json.dumps({**common, 'object': 'chat.completion', 'choices': [
            {'index': 0, 'message': message, 'finish_reason': reason}], 'usage': usage}).encode()
    if call is not None:
        message['tool_calls'] = [{'index': 0, **call}]
    frames = [{**common, 'object': 'chat.completion.chunk', 'choices': [
        {'index': 0, 'delta': delta, 'finish_reason': finish}]}
        for delta, finish in ((message, None), ({}, reason))]
    frames.append({**common, 'object': 'chat.completion.chunk', 'choices': [], 'usage': usage})
    return b''.join(b'data: ' + json.dumps(f).encode() + b'\n\n' for f in frames) + b'data: [DONE]\n\n'


class Fixture:
    def __init__(self, cases=None, commands=None, *, parent_message=None, parent_id=None, observer=None):
        self.observer = observer
        self.cases = CASES if cases is None else cases
        self.commands = commands or {}
        self.command_observations = {}
        self.parent_message = parent_message
        self.parent_id = parent_id
        self.other_primary_ids = set()
        self.auxiliary_requests = 0
        self.calls = []
        self.errors = []
        self.requests = 0
        self.done = False
        self.catalog = []
        self.marker = 'ECC_NATIVE_DONE_' + secrets.token_hex(8)

    def reply(self, data, request_meta=None):
        self.requests += 1
        if self.requests > (100 if self.commands else 24) or data.get('model') != 'probe':
            raise ValueError('request limit or model mismatch')
        stream = data.get('stream', False)
        messages = data.get('messages', [])
        if type(stream) is not bool or not isinstance(messages,list):
            raise ValueError('request shape')
        # A separate command session must actually send the original expanded
        # command and its original agent system prompt to the offline provider.
        # A title request, catalog entry or command admission is not enough.
        user_text = '\n'.join(str(m.get('content', '')) for m in messages if m.get('role') == 'user')
        system_text = '\n'.join(str(m.get('content', '')) for m in messages if m.get('role') in ('system','developer'))
        # Only the designated primary session may advance the parent tool replay.
        # Native command execution also creates root/child and auxiliary requests.
        if self.parent_message is not None:
            meta = request_meta or {}
            sid, kind = meta.get('sessionID'), meta.get('kind')
            if not isinstance(sid, str) or not sid or not isinstance(kind, str) or not kind:
                raise ValueError('missing fixture session identity')
            if kind != 'primary':
                self.auxiliary_requests += 1
                return completion(stream, 'Offline ECC auxiliary')
            if self.parent_message in user_text:
                if self.parent_id is None:
                    self.parent_id = sid
                elif self.parent_id != sid:
                    self.errors.append('ambiguous parent session')
                    return completion(stream, 'Fixture failed')
        for name, spec in self.commands.items():
            if (self.parent_id is None or (request_meta or {}).get('sessionID') != self.parent_id) and 'ECC_R104_COMMAND_'+name in user_text and spec['heading'] in user_text and spec['agent_signature'] in system_text and request_meta and request_meta.get('kind')=='primary' and request_meta.get('sessionID'):
                sid=request_meta['sessionID']
                previous=self.command_observations.get(name)
                if previous and previous['sessionID']!=sid:
                    self.errors.append('ambiguous child session for '+name)
                self.command_observations[name] = {'agent':spec['agent'],'sessionID':sid,'template_seen':True,'agent_prompt_seen':True,
                    'user_sha256':hashlib.sha256(user_text.encode()).hexdigest(),'system_sha256':hashlib.sha256(system_text.encode()).hexdigest()}
                if self.observer and not previous:
                    self.observer.child(name, sid)
                return completion(stream, 'ECC_R104_COMMAND_DONE_'+name)
        if self.parent_message is not None and sid != self.parent_id:
            # Do not mistake a native command root for the parent fixture. The
            # final verdict checks every such primary session against admitted IDs.
            self.other_primary_ids.add(sid)
            return completion(stream, 'Offline ECC auxiliary')
        if any('ECC_R104_COMMAND_'+name in user_text for name in self.commands):
            # Auxiliary model calls may not carry agent instructions. Never use
            # these as evidence or advance the parent fixture.
            return completion(stream, 'Offline ECC auxiliary')
        # OpenCode generates titles separately. No tool-bearing turn => no progress.
        tools = {t['function']['name']: t['function'] for t in data.get('tools', [])
                 if isinstance(t, dict) and isinstance(t.get('function'), dict)}
        if not tools:
            return completion(stream, 'Offline ECC fixture')
        self.catalog = sorted(tools)
        if self.calls and not self.calls[-1]['replayed']:
            row = self.calls[-1]
            replay = any(m.get('role') == 'assistant' and any(
                c.get('id') == row['id'] and c.get('function', {}).get('name') == row['native_name']
                and json.loads(c['function']['arguments']) == row['arguments']
                for c in m.get('tool_calls') or []) for m in messages)
            result = next((m.get('content') for m in messages if m.get('role') == 'tool'
                           and m.get('tool_call_id') == row['id']), None)
            text = result if isinstance(result, str) else json.dumps(result)
            expected = self.cases[len(self.calls)-1][2]
            # Check the known result and reject error-shaped outputs, not merely a tool call.
            row['replayed'] = replay and result is not None
            compact = text.replace(' ', '').replace('\\"', '"')
            row['result_sha256'] = hashlib.sha256(text.encode()).hexdigest()
            row['result_matches'] = (expected is None or expected.replace(' ', '') in compact) and result is not None
            if not row['replayed'] or not row['result_matches']:
                self.errors.append('uncorrelated or incorrect result: '+row['name'])
                return completion(stream, 'Fixture failed')
            if self.observer:
                self.observer.replayed(row, self.command_observations)
        if len(self.calls) == len(self.cases):
            self.done = True
            return completion(stream, self.marker)
        name, arguments, _ = self.cases[len(self.calls)]
        native = next((n for n in (name, name.replace('-', '_')) if n in tools), None)
        if native is None:
            self.errors.append('tool not offered: '+name)
            return completion(stream, 'Fixture failed')
        cid = 'call_ecc_' + secrets.token_hex(8)
        self.calls.append({'id': cid, 'name': name, 'native_name': native, 'arguments': arguments,
                           'replayed': False, 'result_matches': False})
        return completion(stream, call={'id': cid, 'type': 'function', 'function': {
            'name': native, 'arguments': json.dumps(arguments)}})




def native_call_evidence(text, fixture, sid):
    """Correlate every expected result with the actual completed native tool event.

    The R10.4 Mac JSON stream records the provider call id in part.id and the
    native part identifier separately in part.partID. Shell output alone does
    not prove successful execution: native metadata also carries its exit code.
    """
    rows = {}
    errors = []
    if not isinstance(sid, str) or not sid:
        return {'ok': False, 'verified': [], 'errors': ['missing native session']}
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # non-JSON runtime diagnostics are retained separately
        if not isinstance(row, dict) or row.get('sessionID') != sid:
            continue
        if row.get('type') == 'error':
            errors.append('native session error')
        if row.get('type') == 'tool_use':
            part = row.get('part')
            if not isinstance(part, dict) or not isinstance(part.get('id'), str):
                errors.append('malformed native tool event')
                continue
            rows.setdefault(part['id'], []).append(part)
    verified = []
    if len(fixture.calls) != len(fixture.cases):
        errors.append('incomplete fixture calls')
    ids = [call['id'] for call in fixture.calls]
    if len(set(ids)) != len(ids):
        errors.append('duplicate provider call id')
    if set(rows) - set(ids):
        errors.append('unexpected native parent tool event')
    for call in fixture.calls:
        name, cid = call['name'], call['id']
        parts = rows.get(cid, [])
        if len(parts) != 1:
            errors.append('missing or duplicate native result: '+name)
            continue
        part = parts[0]
        state = part.get('state')
        if (part.get('sessionID', sid) != sid or part.get('tool') != call['native_name']
                or not isinstance(state, dict) or state.get('status') != 'completed'
                or state.get('input') != call['arguments']):
            errors.append('incorrect native identity/input/status: '+name)
            continue
        output = state.get('output')
        if (not isinstance(output, str) or not call.get('replayed') or not call.get('result_matches')
                or hashlib.sha256(output.encode()).hexdigest() != call.get('result_sha256')):
            errors.append('native result does not match provider replay: '+name)
            continue
        if name == 'shell':
            # Exact shape observed in the real R10.4 Mac evidence.
            outer = state.get('metadata')
            metadata = outer.get('metadata') if isinstance(outer, dict) else None
            if (not isinstance(metadata, dict) or type(metadata.get('exit')) is not int
                    or metadata['exit'] != 0 or metadata.get('status') != 'completed'
                    or metadata.get('truncated') is not False):
                errors.append('shell exit not proven successful')
                continue
        verified.append({'name': name, 'id': cid, 'result_sha256': call['result_sha256']})
    return {'ok': not errors and len(verified) == len(fixture.cases), 'verified': verified, 'errors': errors}


def vault_roundtrip(first, second, sid, initial, resumed):
    """Require two distinct completed native tool results with the same real memory ID."""
    def output(text, fixture, name):
        calls = [c for c in fixture.calls if c['name'] == name]
        if len(calls) != 1:
            return None
        rows = []
        for line in text.splitlines():
            try:
                row = json.loads(line)
                part = row.get('part', {})
                state = part.get('state', {})
                if (row.get('type') == 'tool_use' and row.get('sessionID') == sid
                        and part.get('id') == calls[0]['id'] and part.get('tool') == name
                        and state.get('status') == 'completed'):
                    rows.append(json.loads(state['output']))
            except (ValueError, TypeError, AttributeError, KeyError):
                continue
        return rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else None
    saved = output(first, initial, 'ecc-memory-save')
    found = output(second, resumed, 'ecc-memory-search')
    if not saved or not found or saved.get('trust') != 'unreviewed' or saved.get('scope') != 'project' or found.get('trust') != 'unreviewed':
        return False
    mid = saved.get('id')
    results = found.get('results')
    return bool(isinstance(mid, str) and mid.startswith('mem_') and isinstance(results, list)
                and any(isinstance(r, dict) and r.get('id') == mid and r.get('trust') == 'unreviewed'
                        and r.get('title') == 'ECC R105 lesson' and 'R105_VAULT_PERSISTENCE_MARKER' in str(r.get('excerpt', '')) for r in results))

def read_events():
    if not EVENTS.exists():
        return []
    lines=EVENTS.read_text().splitlines(keepends=True)
    return [json.loads(line) for line in lines if line.endswith('\n')]



# R11.0: a second, explicitly synthetic workflow in the tested R10.5 image.
# The controller is in the same sandbox, not the admitted R10.2-C gateway.
JOINT_BEFORE = b'const answer = 1;\n'
JOINT_INTERMEDIATE = b'const answer = 2; console.log(answer);\n'
JOINT_AFTER = b'const answer = 3; console.log(answer);\n'
JOINT_TEST = "const fs = require('node:fs'); const value = fs.readFileSync('example.js', 'utf8'); if (!value.includes('const answer = 3;')) { console.log('ECC_R110_TEST_RED'); process.exit(1); } console.log('ECC_R104_NPM_TEST_OK');\n"


def joint_event(event, **fields):
    print('R110_EVENT '+json.dumps({'event':event, **fields}, sort_keys=True), flush=True)


class JointWorkflow:
    def __init__(self, root):
        self.root = root
        self.before = None
        self.codes = []
        self.test_witnesses = []
        self.observed = {}
        self.waited = set()
        self.commit_after = None
        self.baseline = {}

    def git(self, *args):
        env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TZ') if k in os.environ}
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_SYSTEM='/dev/null', GIT_TEMPLATE_DIR='/dev/null')
        return subprocess.run(['git','-c','core.hooksPath=/dev/null','-c','commit.gpgsign=false',
                               '-c','user.name=ECC fixture','-c','user.email=ecc@invalid',*args],
                              cwd=self.root,env=env,check=True,capture_output=True,timeout=15).stdout

    def initialize(self):
        # Git templates are disabled with an actual empty private directory.
        self.git('init','-q','--template=')
        self.git('add','--','.')
        self.git('commit','-qm','fixture commit')
        self.before = self.git('rev-parse','HEAD').decode().strip()
        self.baseline = self.inventory()
        self.test(JOINT_BEFORE, 1, 'BASELINE_RED')

    def inventory(self):
        files = self.git('ls-files','-z').split(b'\0')[:-1]
        result = {}
        for raw in files:
            rel = raw.decode('utf-8')
            file = self.root / rel
            if file.is_symlink() or file.resolve() != file or not file.is_file() or file.stat().st_size > 262144:
                raise ValueError('joint fixture file boundary')
            result[rel] = (hashlib.sha256(file.read_bytes()).hexdigest(), file.stat().st_mode & 0o777)
        return result

    def assert_tree(self, expected):
        if (self.root/'example.js').read_bytes() != expected or self.git('remote') != b'':
            raise ValueError('joint fixture state')
        current = self.inventory()
        expected_files = dict(self.baseline)
        expected_files['example.js'] = (hashlib.sha256(expected).hexdigest(), self.baseline['example.js'][1])
        status = b'' if expected == JOINT_BEFORE else b' M example.js\n'
        if current != expected_files or self.git('status','--porcelain=v1','--untracked-files=all') != status or self.git('rev-parse','HEAD').decode().strip() != self.before:
            raise ValueError('joint unexpected change')

    def test(self, expected, code, event):
        self.assert_tree(expected)
        # Only the controller-created package/test script can run; no user repo.
        env = {k: os.environ[k] for k in ('PATH', 'HOME', 'LANG', 'LC_ALL', 'TZ') if k in os.environ}
        env.update(NPM_CONFIG_OFFLINE='true', NPM_CONFIG_USERCONFIG='/dev/null')
        proc = subprocess.run(['npm','run','test'],cwd=self.root,env=env,capture_output=True,timeout=20)
        marker = b'ECC_R104_NPM_TEST_OK' if code == 0 else b'ECC_R110_TEST_RED'
        self.assert_tree(expected)
        if (proc.returncode != code or marker not in proc.stdout.splitlines()
                or len(proc.stdout) + len(proc.stderr) > 32768):
            raise ValueError('joint unexpected test outcome')
        self.test_witnesses.append({'phase': event, 'exit': proc.returncode,
                                    'source_sha256': hashlib.sha256(expected).hexdigest(),
                                    'test_sha256': self.baseline['fixture-test.js'][0],
                                    'stdout': proc.stdout.decode('utf-8', errors='strict'),
                                    'stderr': proc.stderr.decode('utf-8', errors='strict')})
        self.codes.append(proc.returncode)
        joint_event(event)

    def child(self, name, sid):
        if name not in PRIORITY or name in self.observed or sid in self.observed.values():
            raise ValueError('joint unexpected child')
        self.observed[name] = sid
        joint_event('CHILD_REQUEST', command=name)

    def replayed(self, row, observations):
        name = row['name']
        if name == 'edit':
            new = row['arguments']['newString']+'\n'
            if new.encode() == JOINT_INTERMEDIATE and self.codes == [1] and self.waited == {'plan'}:
                self.test(JOINT_INTERMEDIATE, 1, 'DEVELOPMENT_RED')
            elif new.encode() == JOINT_AFTER and self.codes == [1, 1] and self.waited == {'plan', 'tdd', 'build-fix'}:
                self.test(JOINT_AFTER, 0, 'CORRECTION_GREEN')
            else:
                raise ValueError('joint unexpected edit transition')
        elif name == 'ecc-command-probe':
            cmd = row['arguments']['name']
            phases = {'plan': [1], 'tdd': [1, 1], 'build-fix': [1, 1], 'code-review': [1, 1, 0], 'security': [1, 1, 0]}
            if phases.get(cmd) != self.codes:
                raise ValueError('joint child phase')
            child = self.observed.get(cmd)
            # The plugin's wait result must match the provider-observed child.
            rows = [e for e in read_events() if e.get('event') == 'command-child-waited' and e.get('name') == cmd]
            if (not child or cmd in self.waited or len(rows) != 1 or rows[0].get('childID') != child
                    or observations.get(cmd, {}).get('sessionID') != child):
                raise ValueError('joint child correlation')
            self.waited.add(cmd)
            joint_event('CHILD_WAITED', command=cmd)

    def finish(self, native_ok):
        if not native_ok or self.codes != [1, 1, 0] or set(self.observed) != set(PRIORITY) or self.waited != set(PRIORITY):
            return False
        self.assert_tree(JOINT_AFTER)
        self.git('add','--','example.js')
        self.git('commit','-qm','ECC joint fixture correction')
        self.commit_after = self.git('rev-parse','HEAD').decode().strip()
        if (self.commit_after == self.before or self.git('rev-parse','HEAD^').decode().strip() != self.before
                or self.git('diff-tree','--no-commit-id','--name-only','-r','HEAD') != b'example.js\n'
                or self.git('show','HEAD:example.js') != JOINT_AFTER
                or self.git('status','--porcelain=v1','--untracked-files=all') != b'' or self.git('remote') != b''):
            raise ValueError('joint commit evidence')
        joint_event('COMMIT')
        return True

    def evidence(self):
        return {'test_codes': self.codes, 'test_witnesses': self.test_witnesses, 'before': self.before, 'after': self.commit_after,
                'children_observed': sorted(self.observed), 'children_waited': sorted(self.waited),
                'scope': 'synthetic-same-project-not-admitted-gateway', 'production_ready': False}

def main():
    if os.environ.get('ECC_V2_PORT_EXPERIMENT') != '1':
        raise RuntimeError('offline fixture only')
    # Refuse any routable interface; Docker --network none may expose inactive kernel tunnels.
    import socket
    import fcntl
    import struct
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            flags = struct.unpack_from('H', fcntl.ioctl(sock, 0x8913, struct.pack('256s', name.encode())) ,16)[0]
            if name != 'lo' and flags & 1:
                raise RuntimeError('unexpected active interface')
    workflows = os.environ.get('ECC_V2_WORKFLOWS') == '1'
    packaged = os.environ.get('ECC_V2_PACKAGED') == '1'
    joint_mode = os.environ.get('ECC_V2_JOINT_OFFLINE') == '1'
    if joint_mode and not (packaged and workflows):
        raise RuntimeError('joint workflow requires packaged ECC')
    joint = JointWorkflow(ROOT) if joint_mode else None
    if packaged and not workflows:
        raise RuntimeError('packaged ECC requires the workflow exercise')
    ROOT.mkdir(mode=0o700)
    CONFIG.mkdir(mode=0o700)
    (ROOT/'src').mkdir()
    (ROOT/'coverage').mkdir()
    (ROOT/'example.js').write_text('const answer = 1;\n')
    (ROOT/'src'/'example.js').write_text('export const x = 1;\n')
    (ROOT/'fixture-test.js').write_text(JOINT_TEST if joint else "const assert = require('node:assert/strict'); assert.equal(2+2,4); console.log('ECC_R104_NPM_TEST_OK');\n")
    (ROOT/'package.json').write_text(json.dumps({'name':'ecc-fixture','scripts':{'test':'node fixture-test.js' if workflows else 'true'},
                                              'dependencies':{'fixture-dependency':'1.0.0'},
                                              'devDependencies':{'jest':'1.0.0','eslint':'1.0.0'}}))
    (ROOT/'package-lock.json').write_text('{}')
    (ROOT/'coverage'/'coverage-summary.json').write_text(json.dumps({'total':{'lines':{'total':10,'covered':9,'pct':90}}}))
    if joint:
        joint.initialize()
    else:
        for cmd in (['git','init','-q'],['git','add','.'],['git','-c','user.name=Fixture','-c','user.email=fixture@invalid','commit','-qm','fixture commit']):
            subprocess.run(cmd,cwd=ROOT,check=True,timeout=10)
    # Copy only known installed ECC definitions to a disposable config, not legacy executable plugins.
    installed = Path('/opt/ecc/opencode')
    asset_counts = {}
    for name in ('command','commands','agent','agents','skill','skills','prompts','instructions'):
        p=installed/name
        if p.is_dir():
            # Symlinks to published assets in the immutable V1 image are read-only.
            shutil.copytree(p,CONFIG/name,symlinks=True)
            asset_counts[name]=sum(x.is_file() for x in p.rglob('*'))
    legacy = installed/'opencode.json'
    if not legacy.is_file():
        raise RuntimeError('installed ECC opencode.json missing')
    old=json.loads(legacy.read_text())
    # Use the actual commands and agent declarations, not generated lookalikes. Existing
    # permission/provider/plugin/MCP settings are intentionally not imported into this fixture.
    cfg={k:old[k] for k in ('command','agent','instructions','skills') if k in old}
    plugin_dir=CONFIG/'plugins'/'ecc-port'
    shutil.copytree('/opt/ecc-port',plugin_dir,ignore=shutil.ignore_patterns('native_smoke.py','test_bridge.mjs','__pycache__'))
    if packaged:
        # The image layer stays read-only. The disposable config copy has the
        # same writable directory semantics as the previous R10.4 fixture.
        for item in [plugin_dir, *plugin_dir.rglob('*')]:
            if item.is_symlink():
                raise RuntimeError('unexpected packaged plugin link')
            if item.is_dir():
                item.chmod(0o700)
    cases = list(CASES)
    command_spec = {}
    if workflows:
        migrated, migrated_agents, command_spec = migration(old, installed, json.loads(Path('/opt/ecc-port/source-sha256.json').read_text()))
        # Prevent duplicate Markdown command definitions from overriding the migrated five.
        for folder in ('command','commands'):
            target=CONFIG/folder
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
        cfg.pop('command',None)
        if packaged:
            packaged_catalog = json.loads(Path('/opt/ecc-port/catalog.json').read_text())
            expected_catalog = catalog(Path('/opt/npm-tools/node_modules/ecc-universal'), json.loads(Path('/opt/ecc-port/catalog-sha256.json').read_text()))
            if packaged_catalog != expected_catalog:
                raise RuntimeError('packaged ECC catalog mismatch')
            cfg['commands'] = {**packaged_catalog['commands'], **migrated}
        else:
            cfg['commands']=migrated
        skill_file=CONFIG/'skills'/'tdd-workflow'/'SKILL.md'
        if not skill_file.is_file():
            raise RuntimeError('installed ECC tdd-workflow skill missing')
        skill_text=skill_file.read_text()
        skill_marker=next(line.strip() for line in skill_text.splitlines() if line.startswith('# '))
        if joint:
            cases.append(('edit', {'path': str(ROOT/'example.js'), 'oldString': JOINT_INTERMEDIATE.decode().strip(),
                                   'newString': JOINT_AFTER.decode().strip()}, None))
        cases += [('shell', {'command':'npm run test','workdir':str(ROOT)}, 'ECC_R104_NPM_TEST_OK'),
                  ('skill', {'id':'tdd-workflow'}, skill_marker)]
        if packaged:
            cases.append(('ecc-memory-save', {'title':'ECC R105 lesson', 'body':'R105_VAULT_PERSISTENCE_MARKER'}, '"trust":"unreviewed"'))
        cases += [('ecc-command-probe', {'name':name}, 'ECC command admitted: '+name) for name in PRIORITY]
        if joint:
            commands = {c[1]['name']: c for c in cases if c[0] == 'ecc-command-probe'}
            operations = [c for c in cases if c[0] != 'ecc-command-probe']
            correction = next(i for i,c in enumerate(operations) if c[0] == 'edit' and c[1]['newString'] == JOINT_AFTER.decode().strip())
            cases = [commands['plan'], *operations[:correction], commands['tdd'], commands['build-fix'],
                     *operations[correction:], commands['code-review'], commands['security']]
    parent_message = 'Offline ECC functional fixture only.'
    fixture=Fixture(cases,command_spec,parent_message=parent_message if workflows else None,observer=joint)
    first_fixture=fixture
    resume_fixture=None
    restart_rc=None
    restart_sid=None
    restart_text=''
    restart_record_offset=None
    restart_events=[]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass

        def do_GET(self):
            if self.path != "/v1/models" or self.headers.get("Authorization") != "Bearer "+TOKEN:
                fixture.errors.append("unexpected GET")
                self.send_error(404)
                return
            body=json.dumps({"object":"list","data":[{"id":"probe","object":"model","created":1,"owned_by":"fixture"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            try:
                lengths=self.headers.get_all('Content-Length') or []
                if len(lengths)!=1 or self.headers.get('Transfer-Encoding') is not None:
                    raise ValueError('unexpected body framing')
                size=int(lengths[0])
                if self.path != '/v1/chat/completions' or size<=0 or size>2*1024*1024:
                    raise ValueError('unexpected request')
                if self.headers.get_all('Authorization') != ['Bearer '+TOKEN]:
                    raise ValueError('unexpected token')
                data=json.loads(self.rfile.read(size))
                response=fixture.reply(data,{'sessionID':self.headers.get('x-ecc-fixture-session'),'kind':self.headers.get('x-ecc-fixture-kind')})
                self.send_response(200)
                self.send_header('Content-Type','text/event-stream' if data.get('stream') else 'application/json')
                self.send_header('Content-Length',str(len(response)))
                self.end_headers()
                self.wfile.write(response)
            except Exception as exc:
                fixture.errors.append(type(exc).__name__+': '+str(exc))
                self.send_error(400)

    with HTTPServer(('127.0.0.1',0),Handler) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        # Native V2 fixture configuration, deliberately not part of the qualified pilot.
        rules=[{'action':'*','resource':'*','effect':'deny'}]
        for name,_,_ in cases:
            for n in {name,name.replace('-','_')}:
                rules.append({'action':n,'resource':'*','effect':'allow'})
        rules.extend({'action':n,'resource':'*','effect':'allow'} for n in ('read','glob','grep'))
        cfg.update({'plugins':['./plugins/ecc-port'], 'providers':{'ecc-fixture':{
            'name':'Offline ECC fixture','env':['ECC_FIXTURE_TOKEN'],
            'package':'@opencode/ai/providers/openai-compatible','settings':{
                'baseURL':f'http://127.0.0.1:{server.server_port}/v1','encoding':'none'},
            'models':{'probe':{'name':'probe'}}}},'model':'ecc-fixture/probe','small_model':'ecc-fixture/probe',
            'default_agent':'ecc-port-check','agents':{'ecc-port-check':{'mode':'primary','description':'Offline ECC check',
                'model':'ecc-fixture/probe','steps':24,'permissions':rules},
                **{n:{'model':'ecc-fixture/probe'} for n in ('title','summary','compaction')}},
            'permissions':rules,'policies':[{'action':'provider.use','resource':'*','effect':'deny'},
                  {'action':'provider.use','resource':'ecc-fixture','effect':'allow'}]})
        if workflows:
            if packaged:
                cfg['agents'].update(packaged_catalog['agents'])
                rules.extend({'action':n,'resource':'*','effect':'allow'} for n in ('ecc-memory-search','ecc_memory_search'))
            cfg['agents'].update(migrated_agents)
            rules.append({'action':'skill','resource':'*','effect':'deny'})
            rules.append({'action':'skill','resource':'tdd-workflow','effect':'allow'})
            rules.append({'action':'subagent','resource':'*','effect':'deny'})
            rules.extend({'action':'subagent','resource':agent,'effect':'allow'} for agent in PRIORITY.values())
        # Avoid merging both legacy and native agent sections in this specific exercise.
        # The R10.4 native command map and agent definitions were added above.
        cfg.pop('agent',None)
        # Some installed instructions reference files not present in the export; inventory only here.
        cfg.pop('instructions',None)
        cfg.pop('skills',None)
        (CONFIG/'opencode.json').write_text(json.dumps(cfg))
        env={k:os.environ[k] for k in ('PATH','LANG','LC_ALL','TZ','HOME','XDG_CONFIG_HOME','XDG_DATA_HOME','XDG_STATE_HOME','XDG_CACHE_HOME','ECC_V2_PORT_EXPERIMENT','ECC_V2_WORKFLOWS','ECC_V2_PACKAGED') if k in os.environ}
        env.update(OPENCODE_CONFIG_DIR=str(CONFIG),ECC_FIXTURE_TOKEN=TOKEN,NO_PROXY='*')
        try:
            p=subprocess.run([EXE,'run','--standalone','--agent','ecc-port-check','--model','ecc-fixture/probe','--format','json','--',parent_message],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=150)
            rc=p.returncode
            text=p.stdout.decode(errors='replace')
            diagnostics=(text+'\n'+p.stderr.decode(errors='replace'))
            # The entire project and provider are synthetic; retain diagnostics, bounded.
            print('NATIVE OUTPUT:',diagnostics[-2000000:])
            if len(diagnostics.encode()) > 2000000:
                first_fixture.errors.append('native diagnostic output exceeds evidence limit')
            if workflows and rc==0:
                # Let queued background command calls complete before restarting.
                # Missing evidence is not a pass. This does not await indefinitely.
                until=time.monotonic()+8
                while time.monotonic()<until:
                    observed={v['sessionID'] for v in first_fixture.command_observations.values()}
                    event_rows=read_events()
                    completed={v.get('sessionID') for v in event_rows if v.get('event')=='execution-succeeded'}
                    if len(observed)==len(command_spec) and observed<=completed:
                        break
                    time.sleep(0.2)
                # Resume exactly the original session in a fresh standalone process.
                for line in text.splitlines():
                    try:
                        event=json.loads(line)
                        if event.get('type')=='step_start' and isinstance(event.get('sessionID'),str):
                            restart_sid=event['sessionID']; break
                    except (ValueError,AttributeError):
                        pass
                if restart_sid:
                    restart_record_offset=len(read_events())
                    resume_cases=[('changed-files',{'format':'json'},'"path":"example.js","changeType":"modified"')]
                    if packaged:
                        resume_cases.append(('ecc-memory-search',{'query':'R105_VAULT_PERSISTENCE_MARKER'},'R105_VAULT_PERSISTENCE_MARKER'))
                    resume_fixture=Fixture(resume_cases, parent_message='Resume ECC memory fixture only.', parent_id=restart_sid)
                    fixture=resume_fixture
                    q=subprocess.run([EXE,'run','--standalone','--session',restart_sid,'--agent','ecc-port-check','--model','ecc-fixture/probe','--format','json','--','Resume ECC memory fixture only.'],cwd=ROOT,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=65)
                    restart_rc=q.returncode
                    restart_text=q.stdout.decode(errors='replace')
                    restart_diagnostics=restart_text+'\n'+q.stderr.decode(errors='replace')
                    print('RESTART OUTPUT:',restart_diagnostics[-2000000:])
                    if len(restart_diagnostics.encode()) > 2000000:
                        resume_fixture.errors.append('restart diagnostic output exceeds evidence limit')
                fixture=first_fixture
        except subprocess.TimeoutExpired:
            fixture=first_fixture
            rc=124
            text=''
        finally:
            server.shutdown()
            thread.join(timeout=5)
    records=read_events()
    setup=any(e.get('event')=='setup' and e.get('id')=='ecc.r103.preview' for e in records)
    expected_tools={c[0] for c in CASES if c[0] not in ('edit','shell')}
    if packaged:
        expected_tools.update(('ecc-memory-save','ecc-memory-search'))
    ran={e.get('tool') for e in records if e.get('event')=='tool-result'}
    events={e.get('event') for e in records}
    effect=(ROOT/'example.js').read_bytes()==(JOINT_AFTER if joint else JOINT_INTERMEDIATE)
    ok=(rc==0 and fixture.done and fixture.marker in text and not fixture.errors and setup and
        expected_tools==ran and all(x['replayed'] and x['result_matches'] for x in fixture.calls) and
        {'before','after','console-warning','shell-env'}.issubset(events) and effect)
    workflow_evidence = None
    if workflows:
        admissions={e.get('name') for e in records if e.get('event')=='command-admitted'}
        restart_events=records[restart_record_offset:] if restart_record_offset is not None else []
        restart_ids=set()
        for line in restart_text.splitlines():
            try:
                event=json.loads(line)
                if event.get('type')=='tool_use' and event.get('part',{}).get('tool')=='changed-files':
                    restart_ids.add(event.get('sessionID'))
            except (ValueError,AttributeError):
                pass
        restored=(restart_ids=={restart_sid} and restart_sid is not None and any(e.get('event')=='memory-restored' for e in restart_events) and not any(e.get('event')=='memory-saved' for e in restart_events) and restart_rc==0 and resume_fixture is not None and resume_fixture.done and not resume_fixture.errors and resume_fixture.marker in restart_text and 'memory-saved' in events and 'memory-restored' in events)
        observed_ids={v['sessionID'] for v in first_fixture.command_observations.values()}
        admitted_ids={e.get('sessionID') for e in records if e.get('event')=='command-admitted'}
        completed_ids={e.get('sessionID') for e in records if e.get('event')=='execution-succeeded'}
        first_pids={e.get('pid') for e in records[:restart_record_offset] if e.get('event')=='setup'} if restart_record_offset is not None else set()
        second_pids={e.get('pid') for e in restart_events if e.get('event')=='setup'}
        restored=restored and bool(first_pids) and bool(second_pids) and None not in first_pids|second_pids and first_pids.isdisjoint(second_pids)
        children={e['name']:e.get('childID') for e in records if e.get('event')=='command-child-waited'}
        commands_ok=(children=={n:v['sessionID'] for n,v in first_fixture.command_observations.items()} and admissions==set(command_spec) and set(first_fixture.command_observations)==set(command_spec)
                     and len(observed_ids)==len(command_spec) and len(admitted_ids)==len(command_spec)
                     and observed_ids<=completed_ids and restart_sid not in observed_ids and restart_sid not in admitted_ids
                     and first_fixture.parent_id==restart_sid and restart_sid in completed_ids
                     and first_fixture.other_primary_ids<=admitted_ids|observed_ids
                     and resume_fixture is not None and not resume_fixture.other_primary_ids
                     and resume_fixture.parent_id==restart_sid)
        workflow_evidence={'commands':command_spec,'admitted':sorted(admissions),'provider_observations':first_fixture.command_observations,
                           'commands_ok':commands_ok,'parent_session':first_fixture.parent_id,
                           'other_primary_ids':sorted(first_fixture.other_primary_ids),'auxiliary_requests':first_fixture.auxiliary_requests,
                           'restart_other_primary_ids':sorted(resume_fixture.other_primary_ids) if resume_fixture else [],'linked_children':children,'completed_sessions':sorted(completed_ids-{None}),'first_pids':sorted(first_pids-{None}),'restart_pids':sorted(second_pids-{None}),'restart_session':restart_sid,'restart_exit':restart_rc,'memory_restored':restored,
                           'restart_hook_records':restart_events,'restart_calls':resume_fixture.calls if resume_fixture else [],'restart_errors':resume_fixture.errors if resume_fixture else []}
        vault_ok=not packaged or (resume_fixture is not None and len(resume_fixture.calls)==2 and all(x['replayed'] and x['result_matches'] for x in resume_fixture.calls) and {'ecc-memory-save','ecc-memory-search'}<=ran and vault_roundtrip(text,restart_text,restart_sid,first_fixture,resume_fixture))
        workflow_evidence['vault_persisted']=vault_ok if packaged else None
        if packaged:
            initial_evidence = native_call_evidence(text, first_fixture, restart_sid)
            resumed_evidence = (native_call_evidence(restart_text, resume_fixture, restart_sid)
                                if resume_fixture is not None else {'ok': False, 'errors': ['no resumed process'], 'verified': []})
            workflow_evidence['native_initial'] = initial_evidence
            workflow_evidence['native_resumed'] = resumed_evidence
            ok = ok and initial_evidence['ok'] and resumed_evidence['ok']
        ok=ok and restored and commands_ok and vault_ok
    if joint:
        ok = joint.finish(ok)
        joint_event('PASS' if ok else 'FAIL')
    print(json.dumps({'status':('PASS_R110_JOINT_OFFLINE' if joint else ('PASS_R105_PACKAGED_OFFLINE' if packaged else ('PASS_R104_OFFLINE' if workflows else 'PASS_NATIVE_OFFLINE'))) if ok else 'INCONCLUSIVE_OR_FAIL' ,'exit':rc,
        'setup':setup,'catalog':fixture.catalog,'requests':fixture.requests,'calls':fixture.calls,
        'errors':fixture.errors,'tool_callbacks':sorted(ran),'hook_records':records,
        'effect_verified':effect,'workflows':workflow_evidence,'installed_assets':asset_counts,'commands_declared':len(old.get('command',{})),
        'agent_declarations':len(old.get('agent',{})),
        'packaged_catalog':{'commands':len(packaged_catalog['commands']), 'subagents':len(packaged_catalog['agents']), 'runtime_executed_commands':len(command_spec)} if packaged else None,
        'production_ready':False,'full_ecc_qualified':False,
        **({'joint': joint.evidence()} if joint else {})},indent=2))
    return 0 if ok else 1


if __name__=='__main__':
    raise SystemExit(main())
