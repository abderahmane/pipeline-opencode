"""R10.5: immutable ECC definition catalogue; no V1 executable config migration."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

NAME = re.compile(r'[a-z][a-z0-9-]{0,63}')
HERE = Path(__file__).resolve().parent


def checked(root: Path, relative: str, manifest: dict[str, str]) -> str:
    file = root / relative
    if not file.is_file() or file.resolve() != file or file.stat().st_size > 262144:
        raise ValueError('ECC unexpected definition: ' + relative)
    raw = file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != manifest.get(relative):
        raise ValueError('ECC source digest mismatch: ' + relative)
    return raw.decode('utf-8')


def catalog(package: Path, manifest: dict[str, str]) -> dict:
    package = package.resolve(strict=True)
    if json.loads(checked(package, 'package.json', manifest))['version'] != '2.2.3':
        raise ValueError('ECC version')
    old = json.loads(checked(package, '.opencode/opencode.json', manifest))
    commands, agents = {}, {}
    for name, row in old['agent'].items():
        if not NAME.fullmatch(name):
            raise ValueError('ECC agent name')
        if name == 'build':
            # Keep native primary agent policy separate; never import V1 grants.
            if row['mode'] != 'primary':
                raise ValueError('ECC primary agent')
            continue
        rel = f'.opencode/prompts/agents/{name}.txt'
        if row['mode'] != 'subagent' or row['prompt'] != '{file:prompts/agents/'+name+'.txt}':
            raise ValueError('ECC agent binding')
        system = checked(package, rel, manifest)
        if not system.strip():
            raise ValueError('ECC empty agent prompt')
        agents[name] = {'mode': 'subagent', 'description': row['description'], 'system': system,
                        'steps': 3, 'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'},
                            *[{'action': action, 'resource': '*', 'effect': 'allow'} for action in ('read', 'glob', 'grep')]]}
    for name, row in old['command'].items():
        if not NAME.fullmatch(name) or row['template'] != '{file:commands/'+name+'.md}\n\n$ARGUMENTS':
            raise ValueError('ECC command binding')
        text = checked(package, f'.opencode/commands/{name}.md', manifest)
        if not text.startswith('---\n') or '\n---\n' not in text[4:]:
            raise ValueError('ECC command frontmatter')
        template = text.split('---\n', 2)[2].strip()
        if '$ARGUMENTS' not in template or '!`' in template or '{file:' in template:
            raise ValueError('ECC unsafe template interpolation')
        result = {'description': row['description'], 'template': template}
        if 'agent' in row:
            if row['agent'] not in agents or row.get('subtask') is not True:
                raise ValueError('ECC delegation binding')
            result.update(agent=row['agent'], subagent=True)
        elif row.get('subtask'):
            raise ValueError('ECC missing subagent')
        commands[name] = result
    if len(commands) != 26 or len(agents) != 25 or len(manifest) != 53:
        raise ValueError('ECC catalog incomplete')
    return {'commands': commands, 'agents': agents}


def main() -> None:
    import argparse
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('package', type=Path)
    p.add_argument('output', type=Path)
    args = p.parse_args()
    manifest = json.loads((HERE/'catalog-sha256.json').read_text())
    result = catalog(args.package, manifest)
    args.output.write_text(json.dumps(result, sort_keys=True, indent=2)+'\n')
    print('ECC catalog:', len(result['commands']), 'commands,', len(result['agents']), 'read-only subagents')


if __name__ == '__main__':
    main()
