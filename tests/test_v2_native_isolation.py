"""Isolation des identifiants du serveur natif vis-à-vis des outils de l'agent.

Exécute le garde réel avec Node et un contexte simulé. Le serveur partagé garde
son mot de passe et la clé fournisseur dans son environnement, sa ligne de
commande et /tmp : aucun outil admis ne doit pouvoir les atteindre.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from opencode_pipeline import v2_command_api

GUARD = Path(__file__).resolve().parents[1] / 'scripts/ecc_v2_port/native_guard.mjs'
HARNESS = '''
import fs from 'node:fs';
const {install} = await import(process.argv[1]);
const work = process.argv[2];
let toolHook;
const events = [];
await install({
  model: {transform: async () => {}},
  session: {hook: async () => {}},
  tool: {hook: async (name, fn) => { toolHook = fn; }},
}, e => events.push(e), {provider: 'opencode', id: 'big-pickle', calls: 1, seconds: 60,
    key: 'provider-secret', root: work});
const out = [];
for (const [tool, input] of JSON.parse(process.argv[3])) {
  try { await toolHook({tool, input}); out.push('allowed'); }
  catch (error) { out.push(error.message); }
}
console.log(JSON.stringify(out));
'''


def decide(work: Path, calls: list[tuple[str, dict]]) -> list[str]:
    node = shutil.which('node')
    if node is None:
        pytest.skip('node absent')
    result = subprocess.run(
        [node, '--input-type=module', '-e', HARNESS, GUARD.as_uri(), str(work), json.dumps(calls)],
        capture_output=True, text=True, check=True, timeout=30)
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_agent_tools_cannot_reach_server_credentials(tmp_path):
    work = tmp_path.resolve() / 'work'
    work.mkdir()
    (work / 'environ-link').symlink_to('/proc/self/environ')
    (work / 'tmp-link').symlink_to('/tmp')
    attempts = [(tool, {'path': path}) for tool in ('read', 'grep', 'glob', 'edit', 'write')
                for path in ('/proc/self/environ', '/proc/1/cmdline', '/tmp/r1221-command-server.log',
                             '/tmp/r1221-native-armed', '../../proc/self/environ',
                             'environ-link', 'tmp-link/r1221-command-server.log', '.env')]
    assert set(decide(work, attempts)) == {'native-protected-path'}


def test_agent_has_no_execution_or_network_tool(tmp_path):
    names = ('bash', 'shell', 'patch', 'webfetch', 'websearch', 'task', 'subagent', 'mcp_env')
    result = decide(tmp_path.resolve(), [(name, {'path': '.'}) for name in names])
    assert result == ['native-tool-protected'] * len(names)


def test_glob_pattern_cannot_escape(tmp_path):
    result = decide(tmp_path.resolve(), [('glob', {'pattern': '/proc/**'}),
                                         ('glob', {'pattern': '../../tmp/*'})])
    assert result == ['native-protected-path'] * 2


def test_ordinary_repository_access_remains(tmp_path):
    work = tmp_path.resolve()
    (work / 'app.py').write_text('x = 1\n')
    assert decide(work, [('read', {'path': 'app.py'}), ('write', {'path': 'new.py'}),
                         ('grep', {})]) == ['allowed'] * 3


def test_server_password_is_random_and_never_in_environment_of_controller(monkeypatch):
    monkeypatch.delenv('OPENCODE_SERVER_PASSWORD', raising=False)
    first, second = (v2_command_api.launcher('p', 'a', 'opencode/big-pickle', 'c') for _ in range(2))
    marker = 'export OPENCODE_SERVER_PASSWORD='
    values = [text.split(marker)[1].split()[0] for text in (first, second)]
    assert values[0] != values[1] and all(len(v) == 64 for v in values)
    assert '--hostname 127.0.0.1' in first
