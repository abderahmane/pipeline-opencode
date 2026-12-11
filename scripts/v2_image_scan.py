"""Inspect a local docker-save archive, including superseded layer contents.

No extraction by archive pathname, no Docker execution, no provider calls.
A clean scanner result is coverage evidence, not proof of absence of secrets.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import shutil
import ssl
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from opencode_pipeline.v2_confinement import DIGEST, classify_name
from opencode_pipeline.v2_contract import parse_json
from opencode_pipeline.v2_staging import scan_blobs, scanner_identity
from scripts.v2_campaign_resume import write_json

MAX_ARCHIVE = 12 * 1024**3
MAX_LAYER = 4 * 1024**3
MAX_FILE = 256 * 1024**2
MAX_METADATA = 16 * 1024**2
MAX_ENTRIES = 300_000
MAX_LAYERS = 128
CHUNK = 1024**2
# Only locally defined, fixed error codes may leave the scanner. Never copy
# exception arguments from JSON, tar headers, subprocesses or file paths.
SCAN_ERROR_CODES = frozenset({
    'image-archive-file', 'archive-name', 'archive-size-limit', 'image-id',
    'image-archive-inventory', 'image-metadata-size', 'image-metadata-file',
    'image-metadata-truncated', 'single-image-required', 'image-config-digest-mismatch',
    'image-layer-inventory', 'image-layer-reference-conflict', 'image-base-evidence-mismatch',
    'image-layer-file', 'image-layer-diff-id-mismatch', 'image-base-layer-evidence-mismatch',
    'layer-entry-limit', 'layer-metadata-limit', 'layer-unscannable-file',
    'layer-truncated-file', 'image-archive-changed', 'scanner-identity',
    'scanner-untrusted-mode', 'scanner-digest-mismatch', 'scanner-report-missing-or-invalid',
    'scanner-report-shape', 'scanner-verdict-mismatch', 'scanner-fingerprint-shape',
    'scanner-fingerprint-path',
})



def public_certificate(raw: bytes) -> bool:
    """Accept only complete PEM certificate blocks and whitespace."""
    if len(raw) > 4 * 1024**2:
        return False
    blocks = re.findall(rb'-----BEGIN CERTIFICATE-----[\r\n]+[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----', raw)
    if not blocks:
        return False
    rest = raw
    try:
        for block in blocks:
            rest = rest.replace(block, b'', 1)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(cadata=block.decode('ascii'))
    except (ValueError, UnicodeError, ssl.SSLError):
        return False
    return not rest.strip()


def file_digest(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= MAX_ARCHIVE:
        raise ValueError('image-archive-file')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def normal_name(name: str) -> str:
    while name.startswith('./'):
        name = name[2:]
    if name in ('', '.'):
        return ''
    if classify_name(name) == 'refuse':
        raise ValueError('archive-name')
    return name


class _Readable(Protocol):
    def read(self, size: int, /) -> bytes: ...


def copy_bounded(src: _Readable, dest: BinaryIO, limit: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    count = 0
    while chunk := src.read(CHUNK):
        count += len(chunk)
        if count > limit:
            raise ValueError('archive-size-limit')
        digest.update(chunk)
        dest.write(chunk)
    return count, digest.hexdigest()


def image_scan(path: Path, image: str, scanner: Path, scanner_sha256: str, *, diagnostics: bool = False,
               qualified_base: dict[str, Any] | None = None) -> dict[str, Any]:
    report: dict[str, Any] = {'schema': 'v2-image-layer-scan/1', 'status': 'INCONCLUSIVE', 'image': image,
                              'qualified': False, 'scope': 'docker-save-config-and-all-referenced-layers-scanner-coverage',
                              'layers': [], 'secret_absence_proved': False,
                              'coverage_limit': 'scanner-recognized-content-only-binary-and-nested-formats-not-proven'}
    phase = 'archive-preflight'
    try:
        if not DIGEST.fullmatch(image):
            raise ValueError('image-id')
        scanner_identity(scanner, scanner_sha256)
        archive_sha = file_digest(path)
        report['archive_sha256'] = archive_sha
        phase = 'archive-index'
        with tarfile.open(path, 'r:') as archive, tempfile.TemporaryDirectory(prefix='v2-image-scan-') as tmp:
            index: dict[str, tarfile.TarInfo] = {}
            for member in archive:
                name = normal_name(member.name)
                if member.isdir():
                    continue
                if not name or not member.isfile() or name in index or len(index) >= MAX_ENTRIES:
                    raise ValueError('image-archive-inventory')
                index[name] = member

            def read(name: str) -> bytes:
                member = index[name]
                if member.size > MAX_METADATA:
                    raise ValueError('image-metadata-size')
                src = archive.extractfile(member)
                if src is None:
                    raise ValueError('image-metadata-file')
                with src:
                    raw = src.read(MAX_METADATA + 1)
                if len(raw) != member.size:
                    raise ValueError('image-metadata-truncated')
                return raw

            phase = 'image-manifest'
            manifests = parse_json(read('manifest.json'))
            if not isinstance(manifests, list) or len(manifests) != 1 or not isinstance(manifests[0], dict):
                raise ValueError('single-image-required')
            manifest = manifests[0]
            config_raw = read(normal_name(manifest['Config']))
            if 'sha256:' + hashlib.sha256(config_raw).hexdigest() != image:
                raise ValueError('image-config-digest-mismatch')
            config = parse_json(config_raw)
            diff_ids = config['rootfs']['diff_ids']
            layers = manifest['Layers']
            if (config['rootfs']['type'] != 'layers' or not isinstance(layers, list) or not isinstance(diff_ids, list)
                    or not 0 < len(layers) == len(diff_ids) <= MAX_LAYERS
                    or any(not isinstance(v, str) or not DIGEST.fullmatch(v) for v in diff_ids)
                    or any(not isinstance(v, str) for v in layers)):
                raise ValueError('image-layer-inventory')
            # Content-addressed Docker archives may refer to one physical blob
            # more than once (e.g. repeated empty layers). This is not a duplicate
            # tar member. Each occurrence is still independently hash-checked.
            # A reference cannot represent two different uncompressed digests.
            references: dict[str, str] = {}
            for name, diff_id in zip(layers, diff_ids, strict=True):
                name = normal_name(name)
                if name in references and references[name] != diff_id:
                    raise ValueError('image-layer-reference-conflict')
                references[name] = diff_id
            phase = 'base-evidence'
            # The caller may provide an authenticated historical scan. Reuse
            # only an exact prefix of immutable diff IDs, still checking the
            # uncompressed layer bytes against their content address below.
            reused = []
            if qualified_base is not None:
                reused = qualified_base['layers']
                if (not diagnostics or qualified_base.get('diagnostics_complete') is not True
                        or qualified_base.get('error') or len(reused) > len(diff_ids)
                        or [r['diff_id'] for r in reused] != diff_ids[:len(reused)]
                        or any(r['scan']['status'] not in ('PASS', 'VIOLATION') for r in reused)):
                    raise ValueError('image-base-evidence-mismatch')
            phase = 'config-scan'
            root = Path(tmp)
            config_dir = root / 'config'
            config_dir.mkdir()
            blobs = config_dir / 'blobs'
            blobs.mkdir()
            (blobs / 'b000000').write_bytes(config_raw)
            report['config_scan'] = scan_blobs(config_dir, blobs, scanner, scanner_sha256, 1, fingerprint=True) if diagnostics else scan_blobs(config_dir, blobs, scanner, scanner_sha256, 1)
            if report['config_scan']['status'] != 'PASS' and not diagnostics:
                report['status'] = report['config_scan']['status']
                return report
            shutil.rmtree(config_dir)
            for i, (layer, expected) in enumerate(zip(layers, diff_ids, strict=True)):
                phase = 'layer-bytes'
                work = root / f'layer-{i:03d}'
                work.mkdir()
                layer_file = work / 'layer.tar'
                src = archive.extractfile(index[normal_name(layer)])
                if src is None:
                    raise ValueError('image-layer-file')
                with src, layer_file.open('wb') as dest:
                    magic = src.read(2)
                    src.seek(0)
                    if magic == b'\x1f\x8b':
                        with gzip.GzipFile(fileobj=src) as decompressed:
                            size, actual = copy_bounded(decompressed, dest, MAX_LAYER)
                    else:
                        size, actual = copy_bounded(src, dest, MAX_LAYER)
                if 'sha256:' + actual != expected or not size or size % 512:
                    raise ValueError('image-layer-diff-id-mismatch')
                if i < len(reused):
                    # Exact bytes, same index and scanner identity; no new
                    # review, and never reuse the image config scan.
                    if reused[i]['index'] != i or reused[i]['bytes'] != size:
                        raise ValueError('image-base-layer-evidence-mismatch')
                    report['layers'].append(reused[i])
                    shutil.rmtree(work)
                    continue
                phase = 'layer-inventory'
                blobs = work / 'blobs'
                blobs.mkdir()
                counts = dict.fromkeys(('files', 'links', 'special', 'sensitive_names', 'entries', 'file_bytes'), 0)
                paths: dict[str, str] = {}
                sensitive_paths: list[str] = []
                sensitive_entries: list[dict[str, Any]] = []
                # Names and link destinations are scanned as neutral text too.
                with tarfile.open(layer_file, 'r:') as payload, (blobs / 'metadata').open('w') as meta:
                    for member in payload:
                        name = normal_name(member.name)
                        counts['entries'] += 1
                        if counts['entries'] > MAX_ENTRIES:
                            raise ValueError('layer-entry-limit')
                        sensitive = bool(name and classify_name(name) == 'exclude')
                        if sensitive:
                            counts['sensitive_names'] += 1
                            if diagnostics:
                                sensitive_paths.append(name)
                        meta.write(json.dumps({'name': name, 'link': member.linkname, 'pax': member.pax_headers}, ensure_ascii=True)+'\n')
                        if meta.tell() > MAX_METADATA:
                            raise ValueError('layer-metadata-limit')
                        if member.isfile():
                            src = payload.extractfile(member)
                            counts['file_bytes'] += member.size
                            if src is None or member.size > MAX_FILE or counts['file_bytes'] > MAX_LAYER or member.issparse():
                                raise ValueError('layer-unscannable-file')
                            with src, (blobs / f'b{counts["files"]:06d}').open('wb') as dest:
                                observed, content_sha = copy_bounded(src, dest, MAX_FILE)
                            if observed != member.size:
                                raise ValueError('layer-truncated-file')
                            if diagnostics:
                                paths[f'b{counts["files"]:06d}'] = name
                            counts['files'] += 1
                        elif member.issym() or member.islnk():
                            counts['links'] += 1
                        elif not member.isdir():
                            counts['special'] += 1
                        if diagnostics and sensitive:
                            entry = {'path': name, 'type': member.type.hex(), 'link': member.linkname,
                                     'mode': member.mode, 'size': member.size,
                                     'content_sha256': content_sha if member.isfile() else None}
                            cert = (member.isfile() and member.size <= 4 * 1024**2
                                    and public_certificate((blobs / f'b{counts["files"]-1:06d}').read_bytes()))
                            sensitive_entries.append({'path': name, 'entry_sha256': hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest(),
                                                      'public_certificate': cert})
                phase = 'layer-scan'
                scan = (scan_blobs(work, blobs, scanner, scanner_sha256, counts['files'] + 1, fingerprint=True)
                        if diagnostics else scan_blobs(work, blobs, scanner, scanner_sha256, counts['files'] + 1))
                if diagnostics:
                    for finding in scan.get('fingerprints', []):
                        finding['path'] = paths.get(finding['blob'], '<layer-metadata>')
                        finding['diff_id'] = expected
                        finding['layer'] = i
                    scan['sensitive_paths'] = sensitive_paths
                    scan['sensitive_entries'] = sensitive_entries
                row = {'index': i, 'diff_id': expected, 'bytes': size, **counts, 'scan': scan}
                report['layers'].append(row)
                shutil.rmtree(work)
                if scan['status'] != 'PASS' and not diagnostics:
                    report['status'] = scan['status']
                    return report
            phase = 'archive-recheck'
            if file_digest(path) != archive_sha:
                raise ValueError('image-archive-changed')
            # Sensitive names (including public certificates) need explicit
            # review, not an automatic exception or a secret assertion.
            report['sensitive_names'] = sum(row['sensitive_names'] for row in report['layers'])
            violation = (report['config_scan']['status'] == 'VIOLATION'
                         or any(row['scan']['status'] == 'VIOLATION' for row in report['layers']))
            report['status'] = ('VIOLATION' if violation else
                                'PASS' if not report['sensitive_names'] else 'INCONCLUSIVE')
            if diagnostics:
                report['diagnostics_complete'] = True
                if reused:
                    report['reused_layer_count'] = len(reused)
            if report['sensitive_names'] and not violation:
                report['reason'] = 'sensitive-name-review-required'
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError, tarfile.TarError, subprocess.SubprocessError) as exc:
        report['status'] = 'INCONCLUSIVE'
        report['error'] = type(exc).__name__
        report['error_phase'] = phase
        # str(exc) is never emitted verbatim. Match only known static codes.
        code = exc.args[0] if type(exc) is ValueError and len(exc.args) == 1 else None
        report['error_reason'] = code if isinstance(code, str) and code in SCAN_ERROR_CODES else 'unclassified-scan-error'
        report['diagnostics_complete'] = False
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--image', required=True)
    parser.add_argument('--scanner', type=Path, required=True)
    parser.add_argument('--scanner-sha256', required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--diagnostics', action='store_true', help='Scan every layer and return hashes, not matched values')
    args = parser.parse_args()
    args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    report = image_scan(args.archive, args.image, args.scanner, args.scanner_sha256, diagnostics=args.diagnostics)
    write_json(args.out / 'report.json', report)
    print(json.dumps(report))
    return int(report['status'] != 'PASS')


if __name__ == '__main__':
    raise SystemExit(main())
