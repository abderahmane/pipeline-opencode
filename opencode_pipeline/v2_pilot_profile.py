"""First-pilot edit-only configuration. No execution or admission grant."""
from __future__ import annotations

from collections.abc import Mapping
from fnmatch import fnmatchcase
from typing import Any

from . import ecc_v2, native_v2
from .v2_confinement import classify_name

EDIT_ONLY_DENIED_TOOLS = ('write', 'shell', 'opencode_worktree_remove')
# OpenCode 2.3.0 registers write and patch as separate plugins, but both
# assert the same edit permission. Remove the leaves, not the policy plugin.
EDIT_ONLY_PLUGIN_REMOVALS = ('-opencode.tool.write', '-opencode.tool.patch')


def remove_mutation_plugins(cfg: dict[str, Any]) -> None:
    """Only fresh trusted pilot configurations; no external plugin selector.

    Native removal is independently challenged in G3. It is not a replacement
    for the trusted gateway filter, scoped permissions or export guard.
    """
    existing = cfg.get('plugins', [])
    if existing not in ([], list(EDIT_ONLY_PLUGIN_REMOVALS)):
        raise ValueError('native-plugin-config')
    cfg['plugins'] = list(EDIT_ONLY_PLUGIN_REMOVALS)


def enforce_edit_only(cfg: dict[str, Any], agent: str) -> None:
    """Explicit tool denials in addition to the inherited wildcard rules."""
    rules = [ecc_v2._rule(tool, 'deny') for tool in EDIT_ONLY_DENIED_TOOLS]
    cfg['permissions'] += rules
    cfg['agents'][agent]['permissions'] += rules
    cfg['policies'] += [{'action': 'tool.use', 'resource': tool + ':*', 'effect': 'deny'}
                        for tool in EDIT_ONLY_DENIED_TOOLS]


def restrict_edit_paths(cfg: dict[str, Any], agent: str, editable: tuple[str, ...]) -> None:
    """Native defense in depth; the trusted gateway/export guard remain mandatory.

    Exact relative and absolute paths, never user-controlled glob expressions.
    A runtime that aliases write to edit must still pass the independent G3
    creation AND overwrite challenges; this configuration alone proves nothing.
    """
    if (not editable or len(set(editable)) != len(editable)
            or any(classify_name(p) != 'keep' or any(c in p for c in '*?[]{}') for p in editable)
            or sum(len(p.encode('utf-8')) for p in editable) > 16000):
        raise ValueError('native-edit-scope')
    rules = [ecc_v2._rule('edit', 'deny')]
    for path in sorted(editable):
        rules.extend({'action': 'edit', 'resource': resource, 'effect': 'allow'}
                     for resource in (path, '/work/' + path))
    # Reapply all existing resource-specific denials after the allowlist.
    # Never let a scoped allow override an earlier mandatory denial.
    for section in (cfg['permissions'], cfg['agents'][agent]['permissions']):
        denies = [r for r in section if r.get('action') == 'edit'
                  and r.get('effect') == 'deny' and r.get('resource') != '*']
        if any(fnmatchcase(resource, r['resource']) for r in denies
               for path in editable for resource in (path, '/work/' + path)):
            raise ValueError('native-edit-scope')
        section.extend(rules + denies)


def edit_config(env: Mapping[str, str], *, editable: tuple[str, ...] = ('canary.txt',)) -> dict[str, Any]:
    cfg = ecc_v2.profile_config(ecc_v2.EDIT_ONLY, env)
    provider = native_v2.PROVIDER
    cfg['providers'] = {provider: {
        'name': 'Pipeline budget gateway', 'env': ['PIPELINE_V2_GATEWAY_TOKEN'],
        'package': '@opencode/ai/providers/openai-compatible',
        'settings': {'baseURL': native_v2.BASE_URL, 'encoding': 'none'},
        'models': {'developer': {'name': 'developer'}},
    }}
    cfg['model'] = f'{provider}/developer'
    cfg['small_model'] = cfg['model']
    cfg['agents'][ecc_v2.EDIT_ONLY]['model'] = cfg['model']
    # Do not let title/summary/compaction fall back to an ambient provider.
    for name in ('title', 'summary', 'compaction'):
        cfg['agents'][name] = {'model': cfg['model']}
    cfg['policies'] += [ecc_v2._rule('provider.use', 'deny'),
                        {'action': 'provider.use', 'resource': provider, 'effect': 'allow'}]
    restrict_edit_paths(cfg, ecc_v2.EDIT_ONLY, editable)
    enforce_edit_only(cfg, ecc_v2.EDIT_ONLY)
    remove_mutation_plugins(cfg)
    return cfg
