"""V3.0: inspect the complete pinned ECC export and prepare isolated definitions.

This is not a runtime launcher. No legacy executable configuration, plugin,
provider, MCP server or permission grant is activated by these commands.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from scripts.ecc_v2_port.catalog import HERE, catalog

MAX_ARCHIVE = 32 * 1024**2
MAX_ENTRY = 262144
MAX_ENTRIES = 20000
MANIFESTS = ('catalog-sha256.json', 'source-sha256.json', 'vault-sha256.json')


def pinned_sources() -> dict[str, str]:
    pins: dict[str, str] = {}
    for filename in MANIFESTS:
        for name, sha in json.loads((HERE / filename).read_text()).items():
            path = Path(name)
            if (path.is_absolute() or '..' in path.parts or path.as_posix() != name
                    or not re.fullmatch('[0-9a-f]{64}', sha)
                    or (name in pins and pins[name] != sha)):
                raise ValueError('ECC manifest conflict or invalid entry')
            pins[name] = sha
    return pins


def names(pins: dict[str, str], prefix: str, suffix: str) -> list[str]:
    return sorted(name[len(prefix):-len(suffix)] for name in pins
                  if name.startswith(prefix) and name.endswith(suffix)
                  and '/' not in name[len(prefix):] and name != prefix + 'index' + suffix)


def inventory() -> dict[str, Any]:
    pins = pinned_sources()
    return {
        'schema': 'v3-ecc-catalog/1', 'status': 'SOURCE_EXPORT_REQUIRED',
        'commands': names(pins, '.opencode/commands/', '.md'),
        'agents': names(pins, '.opencode/prompts/agents/', '.txt'),
        'tools': names(pins, '.opencode/tools/', '.ts'),
        'plugin_sources': sorted(k for k in pins if k.startswith('.opencode/plugins/')),
        'memory_sources': sorted(k for k in pins if k.startswith('scripts/lib/')),
        'source_files': len(pins), 'native_runtime_qualified': False,
        'production_ready': False,
    }


def _definitions(archive: Path) -> tuple[dict[str, Any], str]:
    pins = pinned_sources()
    # Open once, refuse symlinks, devices and oversized archives. Extract only
    # pinned regular entries into a private temporary directory, never extractall.
    with os.fdopen(os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ARCHIVE:
            raise ValueError('ECC export type or size')
        with zipfile.ZipFile(stream) as z, tempfile.TemporaryDirectory(prefix='v3-ecc-') as folder:
            rows = z.infolist()
            if len(rows) > MAX_ENTRIES:
                raise ValueError('ECC export too many entries')
            selected: dict[str, zipfile.ZipInfo] = {}
            for row in rows:
                if row.filename not in pins:
                    continue
                kind = stat.S_IFMT(row.external_attr >> 16) if row.create_system == 3 else 0
                if (row.filename in selected or row.is_dir() or kind not in (0, stat.S_IFREG)
                        or row.file_size > MAX_ENTRY or row.flag_bits & 1):
                    raise ValueError('ECC invalid or duplicate source entry')
                selected[row.filename] = row
            if selected.keys() != pins.keys():
                raise ValueError('ECC pinned source missing')
            root = Path(folder).resolve()
            for name, expected in pins.items():
                raw = z.read(selected[name])
                if hashlib.sha256(raw).hexdigest() != expected:
                    raise ValueError('ECC source identity mismatch: ' + name)
                # Only catalogue definitions are materialized; executable plugin
                # source and memory implementations are verified but not loaded.
                if name == 'package.json' or name == '.opencode/opencode.json' or name.startswith(
                    ('.opencode/commands/', '.opencode/prompts/agents/')
                ):
                    destination = root / name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(raw)
            catalogue_pins = {k: v for k, v in pins.items() if (k in ('package.json', '.opencode/opencode.json')
                              or k.startswith(('.opencode/commands/', '.opencode/prompts/agents/')))}
            definitions = catalog(root, catalogue_pins)
    digest = hashlib.sha256(json.dumps(pins, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return definitions, digest


def _verified(archive: Path) -> tuple[dict[str, Any], str]:
    try:
        return _definitions(archive)
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise ValueError('ECC export unreadable or invalid') from exc


def inspect_export(archive: Path) -> dict[str, Any]:
    definitions, digest = _verified(archive)
    row = inventory()
    if set(row['commands']) != set(definitions['commands']) or set(row['agents']) != set(definitions['agents']):
        raise ValueError('ECC catalogue identity')
    row.update(status='SOURCE_VERIFIED_NOT_RUNTIME_QUALIFIED', source_manifest_sha256=digest)
    return row


def prepare_profile(archive: Path, command: str) -> dict[str, Any]:
    definitions, digest = _verified(archive)
    if command not in definitions['commands']:
        raise ValueError('ECC unknown command')
    row = definitions['commands'][command]
    agent = row.get('agent')
    # An isolated fragment, not a resolved launch configuration. It cannot
    # replace the existing mandatory V2 host confinement or policy lock.
    selected = {agent: definitions['agents'][agent]} if agent else {}
    return {'schema': 'v3-ecc-profile/1', 'status': 'PREPARED_NOT_ADMITTED',
            'source_manifest_sha256': digest, 'command': command,
            'definitions': {'commands': {command: row}, 'agents': selected},
            'required_runtime_guards': ['read-only-specialist', 'no-shell', 'no-edit', 'no-network',
                                        'no-legacy-plugin', 'no-mcp', 'no-publication'],
            'launch_authorized': False, 'native_runtime_qualified': False, 'production_ready': False}


def qualification_matrix(archive: Path) -> dict[str, Any]:
    """Plan one bounded native exercise per command, agent and tool.

    A plan is not evidence. Each native witness must be collected separately
    on the admitted runtime; a source hash never implies execution success.
    """
    definitions, digest = _verified(archive)
    rows = [{'kind': 'command', 'name': name, 'agent': row.get('agent'), 'status': 'NOT_RUN'}
            for name, row in sorted(definitions['commands'].items())]
    rows.extend({'kind': 'agent', 'name': name, 'agent': name, 'status': 'NOT_RUN'}
                for name in sorted(definitions['agents']))
    rows.extend({'kind': 'tool', 'name': name, 'agent': None, 'status': 'NOT_RUN'}
                for name in inventory()['tools'])
    return {'schema': 'v3-ecc-matrix/1', 'status': 'PLAN_ONLY',
            'source_manifest_sha256': digest, 'cases': rows,
            'native_runtime_qualified': False, 'production_ready': False}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('inventory')
    inspect = sub.add_parser('inspect')
    inspect.add_argument('archive', type=Path)
    matrix = sub.add_parser('matrix')
    matrix.add_argument('archive', type=Path)
    profile = sub.add_parser('profile')
    profile.add_argument('archive', type=Path)
    profile.add_argument('command')
    args = parser.parse_args()
    try:
        if args.action == 'inventory':
            result = inventory()
        elif args.action == 'inspect':
            result = inspect_export(args.archive)
        elif args.action == 'matrix':
            result = qualification_matrix(args.archive)
        else:
            result = prepare_profile(args.archive, args.command)
    except ValueError as exc:
        parser.exit(2, f'V3 ECC: {exc}\n')
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
