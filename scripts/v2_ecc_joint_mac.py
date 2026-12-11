"""One integrated V2/ECC *synthetic* workflow on the exact tested R10.5 image.

No real model, publication, rebuild, source mount or V1 fallback. The admitted
R10.2-C pipeline and its read/edit boundary are not replaced by this fixture.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

from opencode_pipeline.v2_progress import private_directory
from scripts.v2_ecc_mac_probe import image_id, probe_args

IMAGE = 'sha256:3ca79a5f5ef0f1f1226bb24ebcb6a7b4b0d33dfb28ce123394ec57001a02bea3'
SOURCE = Path(__file__).resolve().parent / 'ecc_v2_port/native_smoke.py'
COMMANDS = ('plan', 'tdd', 'build-fix', 'code-review', 'security')
TOOLS = frozenset(('changed-files', 'run-tests', 'check-coverage', 'dependency-analyzer', 'format-code',
                   'lint-check', 'git-summary', 'security-audit', 'ecc-memory-save', 'ecc-memory-search'))
MAX_LOG = 8 * 1024**2
PREFIX = b'R110_EVENT '
PHASES = ('BASELINE_RED', 'DEVELOPMENT_RED', 'CORRECTION_GREEN', 'COMMIT', 'PASS')


def private_read(root: Path, name: str, maximum: int) -> bytes:
    private_directory(root)
    fd = os.open(root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('joint evidence not private')
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError('joint evidence exceeds bound')
    return raw


def progress(raw: bytes) -> dict[str, Any]:
    """Only finite fixture-controller events; never expose model text or paths."""
    phases: list[str] = []
    children = dict.fromkeys(COMMANDS, 'WAITING')
    # Ignore incomplete last line during a run. The fixture emits single-line JSON.
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b'\n') or not line.startswith(PREFIX):
            continue
        if len(line) > 256:
            raise ValueError('joint progress event too long')
        row = json.loads(line[len(PREFIX):])
        if not isinstance(row, dict):
            raise ValueError('joint progress shape')
        event = row.get('event')
        if phases and phases[-1] in ('PASS', 'FAIL'):
            raise ValueError('joint progress after terminal')
        if event in ('CHILD_REQUEST', 'CHILD_WAITED'):
            name = row.get('command')
            if (set(row) != {'event', 'command'} or not isinstance(name, str) or name not in children
                    or children[name] != ('WAITING' if event == 'CHILD_REQUEST' else 'REQUEST_OBSERVED')):
                raise ValueError('joint progress child')
            required = {'plan': 'BASELINE_RED', 'tdd': 'DEVELOPMENT_RED', 'build-fix': 'DEVELOPMENT_RED',
                        'code-review': 'CORRECTION_GREEN', 'security': 'CORRECTION_GREEN'}
            if not phases or phases[-1] != required[name]:
                raise ValueError('joint progress child phase')
            children[name] = 'REQUEST_OBSERVED' if event == 'CHILD_REQUEST' else 'WAIT_RETURNED'
        elif event == 'FAIL' and set(row) == {'event'}:
            phases.append(event)
        elif isinstance(event, str) and event in PHASES and set(row) == {'event'}:
            if len(phases) >= len(PHASES) or PHASES[len(phases)] != event:
                raise ValueError('joint progress phase order')
            prerequisites = {'DEVELOPMENT_RED': ('plan',), 'CORRECTION_GREEN': ('plan', 'tdd', 'build-fix'),
                             'COMMIT': COMMANDS, 'PASS': COMMANDS}
            if any(children[n] != 'WAIT_RETURNED' for n in prerequisites.get(event, ())):
                raise ValueError('joint progress missing child')
            phases.append(event)
        else:
            raise ValueError('joint progress event')
    return {'scope': 'SYNTHETIC_ECC_SAME_PROJECT', 'phase': phases[-1] if phases else 'STARTING',
            'history': phases, 'children': children, 'production_ready': False}


def final_report(raw: bytes, rc: int) -> dict[str, Any]:
    """Accept only the complete controller report, native checks and commit."""
    state = progress(raw)
    if type(rc) is not int or rc != 0 or state['history'] != list(PHASES):
        raise ValueError('joint native process or phase evidence failed')
    # The original R10.5 report is a pretty-printed JSON object at EOF.
    start = raw.rfind(b'\n{\n')
    if start < 0:
        raise ValueError('joint report missing')
    report = json.loads(raw[start+1:])
    if not isinstance(report, dict):
        raise ValueError('joint report shape')
    joint, workflow = report.get('joint'), report.get('workflows')
    if not isinstance(joint, dict) or not isinstance(workflow, dict):
        raise ValueError('joint native report missing')
    initial, resumed = workflow.get('native_initial'), workflow.get('native_resumed')
    if (report.get('status') != 'PASS_R110_JOINT_OFFLINE' or report.get('exit') != 0
            or report.get('production_ready') is not False or report.get('full_ecc_qualified') is not False
            or report.get('setup') is not True or report.get('effect_verified') is not True
            or report.get('errors') != [] or set(report.get('tool_callbacks', ())) != TOOLS
            or joint.get('test_codes') != [1, 1, 0] or joint.get('production_ready') is not False
            or joint.get('scope') != 'synthetic-same-project-not-admitted-gateway'
            or joint.get('children_observed') != sorted(COMMANDS) or joint.get('children_waited') != sorted(COMMANDS)
            or any(not isinstance(joint.get(k), str) or not re.fullmatch('[a-f0-9]{40}', joint[k]) for k in ('before', 'after'))
            or joint['before'] == joint['after'] or workflow.get('commands_ok') is not True
            or workflow.get('memory_restored') is not True or workflow.get('vault_persisted') is not True
            or not isinstance(initial, dict) or initial.get('ok') is not True or initial.get('errors') != []
            or not isinstance(resumed, dict) or resumed.get('ok') is not True or resumed.get('errors') != []
            or len(initial.get('verified', ())) != 19 or len(resumed.get('verified', ())) != 2):
        raise ValueError('joint native verdict incomplete')
    witnesses = joint.get('test_witnesses')
    if not isinstance(witnesses, list) or len(witnesses) != 3 or any(not isinstance(w, dict) for w in witnesses):
        raise ValueError('joint test witnesses missing')
    expected_sources = (b'const answer = 1;\n', b'const answer = 2; console.log(answer);\n',
                        b'const answer = 3; console.log(answer);\n')
    for row, phase, code, source in zip(witnesses, PHASES[:3], (1, 1, 0), expected_sources, strict=True):
        marker = 'ECC_R104_NPM_TEST_OK' if code == 0 else 'ECC_R110_TEST_RED'
        if (row.get('phase') != phase or type(row.get('exit')) is not int or row['exit'] != code
                or row.get('source_sha256') != hashlib.sha256(source).hexdigest()
                or not isinstance(row.get('test_sha256'), str) or not re.fullmatch('[a-f0-9]{64}', row['test_sha256'])
                or row['test_sha256'] != witnesses[0].get('test_sha256')
                or not isinstance(row.get('stdout'), str) or not isinstance(row.get('stderr'), str)
                or len(row['stdout'].encode()) + len(row['stderr'].encode()) > 32768
                or marker not in row['stdout'].splitlines()):
            raise ValueError('joint test witness inconsistent')
    ids: set[str] = set()
    expected_initial = Counter({**dict.fromkeys(TOOLS - {'ecc-memory-search'}, 1),
                                'edit': 2, 'shell': 2, 'skill': 1, 'ecc-command-probe': 5})
    for checked, calls, expected in ((initial, report.get('calls'), expected_initial),
                                     (resumed, workflow.get('restart_calls'), Counter(('changed-files', 'ecc-memory-search')))):
        rows = checked['verified']
        if (not isinstance(rows, list) or not isinstance(calls, list) or len(rows) != len(calls)
                or any(not isinstance(row, dict) for row in rows) or any(not isinstance(call, dict) for call in calls)
                or Counter(row.get('name') for row in rows) != expected):
            raise ValueError('joint native call inventory')
        for row, call in zip(rows, calls, strict=True):
            cid = row.get('id')
            if (not isinstance(cid, str) or not re.fullmatch('call_ecc_[a-f0-9]{16}', cid) or cid in ids
                    or not isinstance(row.get('result_sha256'), str) or not re.fullmatch('[a-f0-9]{64}', row['result_sha256'])
                    or any(row.get(k) != call.get(k) for k in ('id', 'name', 'result_sha256'))
                    or call.get('replayed') is not True or call.get('result_matches') is not True):
                raise ValueError('joint native call correlation')
            ids.add(cid)
    children, observed, completed = (workflow.get(k) for k in ('linked_children', 'provider_observations', 'completed_sessions'))
    if (not isinstance(children, dict) or set(children) != set(COMMANDS)
            or not isinstance(observed, dict) or set(observed) != set(COMMANDS) or not isinstance(completed, list)
            or any(not isinstance(v, str) or not v or v not in completed for v in children.values())
            or len(set(children.values())) != len(COMMANDS)
            or any(not isinstance(observed[n], dict) or observed[n].get('sessionID') != children[n]
                   or observed[n].get('template_seen') is not True or observed[n].get('agent_prompt_seen') is not True for n in COMMANDS)):
        raise ValueError('joint native child correlation')
    return {'status': 'PASS_R110_JOINT_OFFLINE', 'test_codes': [1, 1, 0], 'native_calls': 21,
            'commands': sorted(COMMANDS), 'commit_before': joint['before'], 'commit_after': joint['after'],
            'scope': 'SYNTHETIC_ECC_SAME_PROJECT', 'production_ready': False, 'qualified': False}


def run_check(parent: Path) -> int:
    out = Path(tempfile.mkdtemp(prefix='R110-ECC-', dir=parent.resolve(strict=True)))
    archive = out.with_suffix('.zip')
    name = 'ecc-' + out.name.lower()
    result: dict[str, Any] = {'status': 'FAIL_OR_INCONCLUSIVE', 'production_ready': False, 'qualified': False}
    print(f'Reports: {out}', flush=True)
    cidfile = out/'container.cid'
    try:
        if image_id(IMAGE) != IMAGE:
            raise ValueError('R10.5 exact image unavailable')
        with tempfile.TemporaryDirectory(prefix='source-', dir=out) as tmp:
            source = Path(tmp) / 'native_smoke.py'
            source.write_bytes(SOURCE.read_bytes())
            source.chmod(0o444)
            result['source_sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
            result['image'] = IMAGE
            command = probe_args(IMAGE, name, 'v2', None)
            command = command[:command.index('--entrypoint')]
            # Reuse the tested default entrypoint; one fixed source file override.
            command += ['--pull', 'never', '--cidfile', str(cidfile), '--env', 'ECC_V2_JOINT_OFFLINE=1', '--mount',
                        f'type=bind,source={source},target=/opt/ecc-port/native_smoke.py,readonly', IMAGE]
            if ',' in str(source):
                raise ValueError('unsupported mount path')
            with (out/'native.log').open('xb') as log:
                os.fchmod(log.fileno(), 0o600)
                p = subprocess.run(['docker', *command], stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, timeout=300)
            raw = private_read(out, 'native.log', MAX_LOG)
            result.update(exit=p.returncode, native_log_sha256=hashlib.sha256(raw).hexdigest())
            result.update(final_report(raw, p.returncode))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        result['error_type'] = type(exc).__name__
        print(f'Incomplete: {type(exc).__name__}', flush=True)
    finally:
        if cidfile.is_file():
            try:
                cid = cidfile.read_text().strip()
                if re.fullmatch('[a-f0-9]{64}', cid):
                    subprocess.run(['docker','rm','-f',cid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=30, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
        with (out/'result.json').open('x') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(result, stream, sort_keys=True, indent=2)
        with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
            for file in (out/'native.log', out/'result.json'):
                if file.is_file() and file.stat().st_size <= MAX_LOG:
                    z.write(file,file.name)
        archive.chmod(0o600)
        print(f'Evidence ZIP: {archive}', flush=True)
    print(result['status'], flush=True)
    return int(result['status'] != 'PASS_R110_JOINT_OFFLINE')


def snapshot(root: Path) -> dict[str, Any]:
    try:
        raw = private_read(root, 'native.log', MAX_LOG)
    except FileNotFoundError:
        raw = b''
    state = progress(raw)
    try:
        row = json.loads(private_read(root, 'result.json', 16384))
    except FileNotFoundError:
        row = None
    state['verdict'] = 'NOT_FINAL'
    if row is not None:
        state['verdict'] = 'FAIL_OR_INCONCLUSIVE'
        if isinstance(row, dict) and row.get('status') == 'PASS_R110_JOINT_OFFLINE':
            if row.get('native_log_sha256') != hashlib.sha256(raw).hexdigest():
                raise ValueError('joint monitor log mismatch')
            rc = row.get('exit')
            if type(rc) is not int:
                raise ValueError('joint native process or phase evidence failed')
            final_report(raw, rc)
            state['verdict'] = 'PASS_R110_JOINT_OFFLINE'
    return state


PAGE = b'''<!doctype html><html lang="fr"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OpenCode V2 / ECC</title><style>body{font:16px system-ui;margin:24px auto;max-width:650px;padding:0 16px}li{padding:8px}small{color:#555}</style>
<h1>OpenCode V2 / ECC</h1><p>Essai synthetique isole. Pas de donnees privees ni de fournisseur reel.</p><h2 id="phase">Chargement</h2><p id="verdict"></p>
<h3>Sous-agents observes</h3><ul id="children"></ul><h3>Etapes observees</h3><ol id="history"></ol><small>Derniere observation seulement. Aucun controle a distance.</small>
<script>const phase={STARTING:'Demarrage',BASELINE_RED:'Test initial echoue',DEVELOPMENT_RED:'Developpement : test echoue',CORRECTION_GREEN:'Correction : test reussi',COMMIT:'Commit local',PASS:'Fin native (verification hote separee)',FAIL:'Echec'};const child={WAITING:'En attente',REQUEST_OBSERVED:'Requete native observee',WAIT_RETURNED:'Attente native terminee'};function items(id,rows){const el=document.getElementById(id);el.replaceChildren();for(const row of rows){const li=document.createElement('li');li.textContent=row;el.append(li);}}async function refresh(){try{const r=await fetch('/status',{cache:'no-store'});if(!r.ok)throw Error();const s=await r.json();document.getElementById('phase').textContent=phase[s.phase];document.getElementById('verdict').textContent=s.verdict;items('children',Object.entries(s.children).map(([n,v])=>n+' : '+child[v]));items('history',s.history.map(x=>phase[x]));}catch{document.getElementById('phase').textContent='Indisponible';document.getElementById('verdict').textContent='';items('children',[]);items('history',[]);}}refresh();setInterval(refresh,2000);</script></html>'''


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='action', required=True)
    run = sub.add_parser('run', help='one offline joint ECC workflow, no image rebuild')
    run.add_argument('--out', type=Path, default=Path.home()/'Downloads')
    for action in ('monitor', 'status'):
        parser = sub.add_parser(action)
        parser.add_argument('--directory', type=Path, required=True)
        if action == 'monitor':
            parser.add_argument('--port', type=int, default=8787)
    args = p.parse_args(argv)
    if args.action == 'run':
        return run_check(args.out)
    root = args.directory.absolute()
    if args.action == 'status':
        print(json.dumps(snapshot(root), sort_keys=True))
        return 0
    if not 1024 <= args.port <= 65535:
        p.error('invalid port')
    from scripts.v2_operator import serve
    serve(root, args.port, reader=snapshot, page=PAGE)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
