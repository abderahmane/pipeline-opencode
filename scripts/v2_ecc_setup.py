"""R11.4: bounded resource discovery; never create an image/scanner trust grant."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

from opencode_pipeline import v2_image_lock
from opencode_pipeline.v2_confinement import seccomp_digest
from opencode_pipeline.v2_docker import Docker
from opencode_pipeline.v2_image_lock import digest, load_lock, sha
from opencode_pipeline.v2_staging import scanner_identity
from scripts import v2_ecc_local as local

policy_key = v2_image_lock.policy_key

ROOT = Path(__file__).resolve().parents[1]
QUALIFIED = ROOT / 'docs/v2/r114-qualified'
LOCK_SHA = '3f2705427d28976469abd4494326d3bf66f51a06e67381debe04f4e1a5e9fc72'
PLACEHOLDER_SHA = 'REPLACE_WITH_VERIFIED_SHA256'


def placeholder(value: str) -> bool:
    return value.startswith('/absolute/') or value.startswith('REPLACE_WITH_')


def read_historical_lock(path: Path, seccomp: Path) -> dict[str, Any]:
    """Authenticate pinned historical identities, never admit a current runtime."""
    # Auto-selection is restricted to the exact previously verified reference.
    if sha(path) != LOCK_SHA:
        raise ValueError('unknown-auto-lock')
    row = json.loads(path.read_text())
    if (row['review_sha256'] != sha(ROOT / 'docs/v2/q1-review.json')
            or row['content_key'] != digest({k: v for k, v in row.items() if k != 'content_key'})
            or row['seccomp_sha256'] != seccomp_digest(json.loads(seccomp.read_text()))):
        raise ValueError('reference-lock-context-mismatch')
    for role, expected in row['images'].items():
        report = path.parent / (role + '-image.json')
        if sha(report) != expected['report_sha256']:
            raise ValueError('image-evidence-changed')
    return cast(dict[str, Any], row)


def read_lock(path: Path, seccomp: Path) -> dict[str, Any]:
    row = read_historical_lock(path, seccomp)
    if row['policy_key'] != policy_key():
        raise ValueError('reference-lock-context-mismatch')
    return row


def executable_platform(path: Path) -> bool:
    # Only a basic format check, not an alternative to the trusted digest.
    with path.open('rb') as stream:
        magic = stream.read(4)
    if sys.platform == 'darwin':
        return magic in (b'\xfe\xed\xfa\xce', b'\xce\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xcf\xfa\xed\xfe',
                         b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca', b'\xca\xfe\xba\xbf', b'\xbf\xba\xfe\xca')
    if sys.platform.startswith('linux'):
        return magic == b'\x7fELF'
    return False


def scanner_candidates(home: Path, lock: Path) -> list[Path]:
    downloads = home / 'Downloads'
    candidates = [lock.parent / 'gitleaks', home / '.local/bin/gitleaks', downloads / 'gitleaks']
    found = shutil.which('gitleaks')
    if found:
        candidates.append(Path(found))
    candidates.extend(p / 'gitleaks' for p in sorted(downloads.glob('opencode-r9-tools.*'))[:64])
    resolved = []
    for candidate in candidates:
        try:
            resolved.append(candidate.resolve())
        except (OSError, RuntimeError):
            continue
    return list(dict.fromkeys(resolved))


def discover(row: dict[str, Any], *, home: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return a profile proposal and independent blockers; no provider or task execution."""
    home = home or Path.home()
    proposal = dict(row)
    blockers: list[dict[str, Any]] = []
    observed: dict[str, Any] = {}
    lock: dict[str, Any] | None = None

    def blocked(code: str, **details: Any) -> None:
        blockers.append({'code': code, **details})

    auto_lock = placeholder(row['lock'])
    auto_seccomp = placeholder(row['seccomp'])
    lock_path = QUALIFIED / 'agent-image.lock.json' if auto_lock else Path(row['lock'])
    seccomp = QUALIFIED / 'seccomp.json' if auto_seccomp and auto_lock else Path(row['seccomp'])
    # Explicit custom inputs are not silently replaced or granted trust. They
    # use the original load_lock contract with the operator's pinned scanner.
    try:
        if auto_lock or sha(lock_path) == LOCK_SHA:
            if auto_seccomp:
                seccomp = QUALIFIED / 'seccomp.json'
            lock = read_lock(lock_path, seccomp)
            if row['scanner_sha256'] not in (PLACEHOLDER_SHA, lock['scanner_sha256']):
                blocked('scanner-pin-conflicts-with-lock')
            else:
                proposal['scanner_sha256'] = lock['scanner_sha256']
            proposal.update(lock=str(lock_path), seccomp=str(seccomp))
            observed['lock'] = 'PINNED_REFERENCE_VERIFIED'
        else:
            observed['lock'] = 'EXPLICIT_REQUIRES_VALIDATION'
    except (OSError, ValueError, KeyError, TypeError):
        blocked('qualified-lock-or-seccomp-invalid')

    expected = proposal['scanner_sha256']
    scanner = None
    explicit = not placeholder(row['scanner'])
    candidates = [Path(row['scanner'])] if explicit else scanner_candidates(home, lock_path)
    found = 0
    wrong_platform = 0
    for path in candidates:
        if not path.is_file():
            continue
        found += 1
        try:
            scanner_identity(path, expected)
            if not executable_platform(path):
                wrong_platform += 1
                continue
            scanner = path
            break
        except (OSError, ValueError):
            continue
    if scanner is None:
        known_linux_pin = lock is not None and lock.get('scanner_sha256') == expected and expected == (
            '88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509')
        incompatible = wrong_platform or (known_linux_pin and sys.platform == 'darwin')
        blocked('scanner-platform-incompatible' if incompatible else 'scanner-pinned-binary-missing',
                expected_sha256=expected if expected != PLACEHOLDER_SHA else None, candidates_found=found,
                host_platform=sys.platform)
    else:
        proposal['scanner'] = str(scanner)
        observed['scanner'] = 'PIN_AND_FORMAT_VERIFIED'
        try:
            lock = load_lock(lock_path, seccomp, scanner, expected)
            observed['lock'] = 'VALIDATED'
        except (OSError, ValueError, KeyError, TypeError):
            blocked('qualified-lock-validation-failed')

    # Inspection only. No pull/build/load/start/stop or calls to the model.
    try:
        docker = Docker()
    except (OSError, RuntimeError, ValueError):
        docker = None
        blocked('docker-unavailable-or-not-local')
    if docker is not None:
        images = {'ecc': local.candidate_image()}
        if lock is not None:
            images.update({role: item['image_id'] for role, item in lock['images'].items()})
        observed['images_present'] = []
        for role, image in images.items():
            try:
                docker.image(image)
                observed['images_present'].append(role)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                blocked('exact-image-missing-or-invalid', role=role, image_id=image)
    if (row['provider'] == 'local-model' or row['network'] == 'private-model' or placeholder(row['model'])):
        blocked('provider-profile-not-configured')
    elif docker is not None:
        try:
            local.endpoint(docker, row['network'], row['provider'])
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            blocked('provider-not-running-on-dedicated-internal-network')
    return proposal, {'status': 'BLOCKED' if blockers else 'RESOURCES_FOUND', 'blockers': blockers,
                      'observed': observed, 'provider_called': False, 'production_ready': False}


def setup(path: Path, *, apply: bool = False) -> tuple[dict[str, Any], int]:
    from scripts.v2_ecc_launch import load_config
    if path.is_symlink() or not path.is_file():
        raise ValueError('profile-file-required')
    with path.open('rb') as stream:
        raw = stream.read(32769)
    if len(raw) > 32768:
        raise ValueError('profile-size')
    args = load_config(path)
    row = json.loads(raw)
    # Verify that we operate on the same profile validated by load_config.
    if path.read_bytes() != raw or str(args.source) != row['source']:
        raise ValueError('profile-changed')
    proposal, report = discover(row)
    changes = sorted(k for k in row if proposal[k] != row[k])
    report['fields_detected'] = changes
    report['profile_updated'] = False
    if apply and changes:
        fd, tmp = tempfile.mkstemp(prefix='.ecc-profile-', dir=path.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(proposal, stream, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            if path.is_symlink() or path.read_bytes() != raw:
                raise ValueError('profile-changed')
            os.replace(tmp, path)
            report['profile_updated'] = True
        finally:
            Path(tmp).unlink(missing_ok=True)
    return report, int(bool(report['blockers']))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    cli = parser.parse_args()
    try:
        report, code = setup(cli.config, apply=cli.apply)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        report, code = {'status': 'BLOCKED', 'error_type': type(exc).__name__,
                        'production_ready': False, 'provider_called': False}, 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
