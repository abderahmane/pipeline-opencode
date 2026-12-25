"""Prepare locked npm dependencies without executing project scripts or code on host.

The only network reads from target input are integrity-pinned public npm tarballs.
Installation runs in a disposable build stage with no network and scripts off.
The test runtime receives only its immutable dependency tree, not the cache or
credentials. Unsupported lock formats are diagnosed rather than silently using
an unpinned install.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from opencode_pipeline.operational_limits import setting
from opencode_pipeline.v2_real_git import git
from opencode_pipeline.v2_staging import scan_blobs

MAX_TARBALL = setting('v2_actions_node_deps.max_tarball', 128 * 1024**2)
MAX_TOTAL = setting('v2_actions_node_deps.max_total', 512 * 1024**2)


def packages(package: dict, lock: dict | None) -> list[tuple[str, str]]:
    if not isinstance(package, dict):
        raise ValueError('npm-package-json-invalid')
    needed = any(package.get(k) for k in ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies'))
    if lock is None:
        if needed or package.get('workspaces'):
            raise ValueError('npm-lockfile-required-for-dependencies')
        return []
    if (not isinstance(lock, dict) or lock.get('lockfileVersion') not in (2, 3)
            or not isinstance(lock.get('packages'), dict) or package.get('workspaces')):
        raise ValueError('npm-lockfile-format-unsupported')
    rows = lock['packages']
    if not isinstance(rows.get(''), dict):
        raise ValueError('npm-lockfile-root-missing')
    root = rows['']
    for field in ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies'):
        if package.get(field, {}) != root.get(field, {}):
            raise ValueError('npm-lockfile-out-of-sync')
    result = []
    for name, item in rows.items():
        if not name:
            continue
        if not isinstance(item, dict) or item.get('link') or item.get('inBundle'):
            raise ValueError('npm-lockfile-nonregistry-dependency')
        url, integrity = item.get('resolved'), item.get('integrity')
        if not isinstance(url, str) or not isinstance(integrity, str):
            raise ValueError('npm-lockfile-unpinned-dependency')
        parts = urlsplit(url)
        if (parts.scheme != 'https' or parts.netloc != 'registry.npmjs.org'
                or parts.query or parts.fragment or not parts.path.endswith('.tgz')
                or not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', integrity)):
            raise ValueError('npm-lockfile-nonregistry-or-unverified-dependency')
        result.append((url, integrity))
    return sorted(set(result))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None

def _download_once(url: str, integrity: str, target: Path, remaining: int) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    h = hashlib.sha512()
    total = 0
    try:
        with opener.open(url, timeout=setting('v2_actions_node_deps.download_timeout', 30)) as response, target.open('xb') as out:
            if response.status != 200:
                raise ValueError('npm-tarball-download-failed')
            while chunk := response.read(1024*1024):
                total += len(chunk)
                if total > min(MAX_TARBALL, remaining):
                    raise ValueError('npm-dependency-download-budget')
                h.update(chunk)
                out.write(chunk)
        if not total or 'sha512-' + base64.b64encode(h.digest()).decode() != integrity:
            raise ValueError('npm-tarball-integrity-mismatch')
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return total

def download(
    url: str,
    integrity: str,
    target: Path,
    remaining: int,
) -> int:
    attempts = max(
        1,
        setting('v2_actions_node_deps.download_attempts', 3),
    )
    delay = max(
        0,
        setting('v2_actions_node_deps.retry_delay', 5),
    )

    for attempt in range(1, attempts + 1):
        try:
            return _download_once(
                url, integrity, target, remaining
            )

        except urllib.error.HTTPError as exc:
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise
            reason = f'HTTP-{exc.code}'

        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ssl.SSLCertVerificationError):
                raise ValueError('npm-tls-verification-failed') from None
            reason = type(exc.reason).__name__

        except (
            TimeoutError,
            ConnectionError,
            http.client.IncompleteRead,
        ) as exc:
            reason = type(exc).__name__

        print(
            f'V2 | npm download | '
            f'attempt={attempt}/{attempts} | '
            f'reason={reason}',
            file=sys.stderr,
            flush=True,
        )

        if attempt == attempts:
            raise ValueError(
                'npm-download-retries-exhausted'
            )

        time.sleep(delay * attempt)

    raise RuntimeError('npm-download-unreachable')

def stage(source: Path, commit: str, files: dict, context: Path, scanner: Path, scanner_sha: str) -> bool:
    if 'package.json' not in files:
        return False  # node-native without a package manifest
    package_raw = git(source, 'show', commit + ':package.json', limit=setting('v2_actions_node_deps.max_manifest_bytes', 8388608))
    lock_raw = (git(source, 'show', commit + ':package-lock.json', limit=setting('v2_actions_node_deps.max_manifest_bytes', 8388608))
                if 'package-lock.json' in files else None)
    package = json.loads(package_raw)
    lock = json.loads(lock_raw) if lock_raw is not None else None
    refs = packages(package, lock)
    if not refs:
        return False
    if lock_raw is None:
        raise ValueError('npm-lockfile-required-for-dependencies')
    context.mkdir()
    blobs = context.parent / (context.name + '-scan')
    blobs.mkdir()
    inputs = blobs / 'blobs'
    inputs.mkdir()
    (inputs / 'b000000').write_bytes(package_raw)
    (inputs / 'b000001').write_bytes(lock_raw)
    if scan_blobs(blobs, inputs, scanner, scanner_sha, 2)['status'] != 'PASS':
        raise ValueError('npm-manifest-secret-scan')
    (context / 'package.json').write_bytes(package_raw)
    (context / 'package-lock.json').write_bytes(lock_raw)
    cache = context / 'tarballs'
    cache.mkdir()
    remaining = MAX_TOTAL
    for index, (url, integrity) in enumerate(refs):
        remaining -= download(url, integrity, cache / f'{index:06d}.tgz', remaining)
    return True


def recipe(base: str, *, quarantine: bool = False) -> str:
    # The offline install cannot fetch a new package, git ref or external URL.
    # Package scripts, binary postinstalls and all target source are excluded.
    return ('FROM ' + base + ' AS dependency-build\nUSER root\n'
            'WORKDIR /dependency-build\nCOPY package.json package-lock.json ./\nCOPY tarballs/ /tarballs/\n'
            'RUN set -eu; for f in /tarballs/*.tgz; do npm cache add "$f" --cache /tmp/npm-cache --offline --ignore-scripts; done; '
            'npm ci --offline --ignore-scripts --no-audit --no-fund --cache /tmp/npm-cache\n'
            + ('COPY quarantine-plan.json quarantine-remove.cjs /tmp/npm-quarantine/\n'
               'RUN node /tmp/npm-quarantine/quarantine-remove.cjs /tmp/npm-quarantine/quarantine-plan.json\n' if quarantine else '')
            + 'FROM ' + base + '\nCOPY --from=dependency-build /dependency-build/node_modules/ /node_modules/\n'
            'USER 1000:1000\nWORKDIR /work\n')
