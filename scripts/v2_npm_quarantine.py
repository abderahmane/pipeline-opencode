"""Remove only scanner-flagged, provenance-verified non-runtime npm metadata.

No scanner suppression: reinstall offline, remove exact bytes before final COPY,
then scan the entire new image. Unknown or changed metadata remains blocking.
"""
from __future__ import annotations

import json
import os
import re
import tarfile
from pathlib import Path

from opencode_pipeline.v2_image_lock import digest
from scripts.v2_public_review import package_content


def enabled() -> bool:
    value = os.environ.get('V2_NPM_METADATA_QUARANTINE', 'true')
    if value not in ('true', 'false'):
        raise ValueError('npm-metadata-quarantine-policy')
    return value == 'true'


def metadata_type(relative: str, raw: bytes) -> str | None:
    if relative in ('.coveralls.yml', '.coveralls.yaml'):
        return 'dependency-ci-coverage-config'
    if relative.endswith(('.js.map', '.mjs.map', '.cjs.map', '.ts.map', '.css.map')):
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError):
            return None
        if (isinstance(data, dict) and data.get('version') == 3
                and ((isinstance(data.get('sources'), list) and isinstance(data.get('mappings'), str))
                     or isinstance(data.get('sections'), list))):
            return 'source-map'
    return None


def quarantine_plan(context: Path, resolution: dict) -> list[dict]:
    result: dict[str, dict] = {}
    # Candidates are generated only for added test layers with exact archive proof.
    candidates = resolution.get('public_review_candidates', [])
    for row in resolution['remaining']:
        if row.get('kind') != 'finding' or row.get('rule') != 'generic-api-key':
            continue
        fields = ('path', 'rule', 'line', 'file_sha256', 'value_sha256')
        hits = [c for c in candidates if all(row.get(k) == c.get(k) for k in fields)]
        if len(hits) != 1 or digest({k: v for k, v in row.items() if k != 'identity'}) != row.get('identity'):
            continue
        path = row['path']
        if not re.fullmatch(r'node_modules/[A-Za-z0-9_./@+~-]+', path) or any(p in ('', '.', '..') for p in path.split('/')):
            continue
        try:
            proof = package_content(context, row)
        except (OSError, ValueError, KeyError, TypeError, tarfile.TarError):
            continue
        if proof is None:
            continue
        integrity, raw, relative = proof
        if hits[0].get('package_integrity') != integrity:
            continue
        kind = metadata_type(relative, raw)
        if kind is not None:
            result[path] = {'path': path, 'file_sha256': row['file_sha256'],
                            'package_integrity': integrity, 'kind': kind}
    return [result[k] for k in sorted(result)]


# Standalone offline script. Validate the entire plan before deleting anything.
# No paths or bytes printed on failure. No project or package code imported.
REMOVE_SCRIPT = r"""
const fs = require('node:fs'), p = require('node:path'), crypto = require('node:crypto');
try {
  const root = fs.realpathSync(process.cwd());
  const plan = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
  if (!Array.isArray(plan)) throw Error();
  const files = plan.map(row => {
    if (!/^node_modules\/[A-Za-z0-9_./@+~-]+$/.test(row.path) ||
        row.path.split('/').some(x => !x || x === '.' || x === '..') ||
        !/^[a-f0-9]{64}$/.test(row.file_sha256)) throw Error();
    const f = p.resolve(root, row.path);
    if (!f.startsWith(root + '/node_modules/') || fs.realpathSync(f) !== f ||
        !fs.lstatSync(f).isFile()) throw Error();
    if (crypto.createHash('sha256').update(fs.readFileSync(f)).digest('hex') !== row.file_sha256) throw Error();
    return f;
  });
  if (new Set(files).size !== files.length) throw Error();
  for (const f of files) fs.unlinkSync(f);
  console.log('npm metadata quarantined: ' + files.length);
} catch (_) {
  console.error('npm-metadata-quarantine-integrity');
  process.exitCode = 1;
}
"""
