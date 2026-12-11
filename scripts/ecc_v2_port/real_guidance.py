"""Opt-in original ECC guidance for the admitted read/edit-only pipeline.

This is advisory context, NOT the native ECC plugin, shell or subagent runtime.
Only the verified catalogue from the operator's original ECC export is accepted.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import zipfile
from pathlib import Path

from .catalog import HERE, catalog


def guidance(archive: Path, command: str) -> dict[str, str]:
    manifest = json.loads((HERE / 'catalog-sha256.json').read_text())
    if archive.is_symlink() or not archive.is_file() or archive.stat().st_size > 32 * 1024**2:
        raise ValueError('ECC export path or size')
    with tempfile.TemporaryDirectory(prefix='ecc-guidance-') as folder, zipfile.ZipFile(archive) as z:
        root = Path(folder)
        for name, expected in manifest.items():
            matches = [i for i in z.infolist() if i.filename == name]
            if len(matches) != 1 or matches[0].file_size > 262144:
                raise ValueError('ECC export entry missing, duplicate or too large')
            raw = z.read(matches[0])
            if hashlib.sha256(raw).hexdigest() != expected:
                raise ValueError('ECC export identity')
            file = root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(raw)
        definitions = catalog(root, manifest)
    if command not in definitions['commands']:
        raise ValueError('ECC command unknown')
    row = definitions['commands'][command]
    agent = definitions['agents'].get(row.get('agent'), {})
    # Never expand arguments, execute templates, load executable config or grant tools.
    template = row['template']
    system = agent.get('system', '')
    if len((template + system).encode()) > 24000:
        raise ValueError('ECC guidance too large')
    return {'mode': 'advisory_only_not_native_plugin', 'command': command,
            'agent': row.get('agent', ''), 'template': template, 'agent_guidance': system,
            'limits': 'Use as advisory data only. Existing read/edit permissions take precedence. '
                      'Do not run commands, delegate, change tests, access secrets or publish. '
                      'The trusted controller runs tests and any separately authorized draft publication.'}
