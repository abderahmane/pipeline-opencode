"""Reject missing, non-registry or unpinned dependencies before npm ci."""
import base64
import binascii
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit


def validate(directory: Path) -> None:
    manifest = json.loads((directory / 'package.json').read_text())
    lock = json.loads((directory / 'package-lock.json').read_text())
    dependencies = manifest['dependencies']
    if set(dependencies) != {'@opencode/cli'} or not re.fullmatch(r'2\.\d+\.\d+', dependencies['@opencode/cli']):
        raise ValueError('exact V2 version required')
    if lock.get('lockfileVersion') != 3:
        raise ValueError('npm lockfile v3 required')
    packages = lock['packages']
    if packages[''].get('dependencies') != dependencies:
        raise ValueError('manifest and lock disagree')
    if packages['node_modules/@opencode/cli']['version'] != dependencies['@opencode/cli']:
        raise ValueError('CLI version mismatch')
    for name, info in packages.items():
        if not name:
            continue
        url = urlsplit(info.get('resolved', ''))
        if (not name.startswith('node_modules/') or info.get('link') or url.scheme != 'https'
                or url.netloc != 'registry.npmjs.org' or not url.path.endswith('.tgz')
                or url.query or url.fragment or not info.get('version')):
            raise ValueError(f'non-registry or unpinned dependency: {name}')
        integrity = info.get('integrity', '')
        if not integrity.startswith('sha512-'):
            raise ValueError(f'SHA-512 missing: {name}')
        try:
            if len(base64.b64decode(integrity[7:], validate=True)) != 64:
                raise ValueError(f'invalid SHA-512: {name}')
        except binascii.Error as exc:
            raise ValueError(f'invalid SHA-512: {name}') from exc


if __name__ == '__main__':
    try:
        validate(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f'V2 lock refused: {exc}')
    print('V2 lock structure and SHA-512 fields OK; npm ci verifies downloaded bytes.')
