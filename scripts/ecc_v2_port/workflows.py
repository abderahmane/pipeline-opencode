"""R10.4 fixture-only migration of the five priority ECC commands.

Original templates and agents come from the verified installed ECC package. No
legacy executable plugins, provider configs, or automatic approvals are imported.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

PRIORITY = {'plan': 'planner', 'tdd': 'tdd-guide', 'code-review': 'code-reviewer',
            'security': 'security-reviewer', 'build-fix': 'build-error-resolver'}


def migration(old, installed: Path, manifest=None):
    commands, agents, evidence = {}, {}, {}
    for name, agent in PRIORITY.items():
        cmd, profile = old['command'][name], old['agent'][agent]
        if cmd['agent'] != agent or cmd.get('subtask') is not True or profile['mode'] != 'subagent':
            raise ValueError('unexpected ECC command/agent binding')
        # Only the actual five published templates, never arbitrary file references.
        command_file=installed/'commands'/f'{name}.md'
        agent_file=installed/'prompts'/'agents'/f'{agent}.txt'
        if manifest is not None:
            for file in (command_file,agent_file):
                key='.opencode/'+file.relative_to(installed).as_posix()
                if hashlib.sha256(file.read_bytes()).hexdigest()!=manifest.get(key):
                    raise ValueError('ECC installed definition differs from verified export: '+key)
        text = command_file.read_text()
        prompt = agent_file.read_text()
        if not text.startswith('---\n') or '\n---\n' not in text[4:]:
            raise ValueError('invalid ECC Markdown')
        body = text.split('---\n', 2)[2].strip()
        if '!`' in body or '{file:' in body or not '$ARGUMENTS' in body:
            raise ValueError('unsafe or unsupported ECC command template')
        heading = next(line for line in body.splitlines() if line.startswith('# '))
        first_line = next(line for line in prompt.splitlines() if line.strip())
        if not re.fullmatch(r'[a-z-]+', name) or not first_line:
            raise ValueError('invalid ECC definition')
        # All child agents are deliberately read-only in this probe. Do not import
        # V1 permission grants, even for commands intended for coding.
        commands[name] = {'description': cmd['description'], 'template': body,
                          'agent': agent, 'subagent': True}
        agents[agent] = {'mode': 'subagent', 'description': profile['description'],
                         'system': prompt, 'model': 'ecc-fixture/probe', 'steps': 3,
                         'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'},
                                         *[{'action': t, 'resource': '*', 'effect': 'allow'}
                                           for t in ('read', 'glob', 'grep')]]}
        evidence[name] = {'agent': agent, 'heading': heading, 'agent_signature': first_line,
                          'template_sha256': hashlib.sha256(body.encode()).hexdigest(),
                          'agent_sha256': hashlib.sha256(prompt.encode()).hexdigest()}
    return commands, agents, evidence
