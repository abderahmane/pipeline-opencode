"""Read-only dependency inventory and conservative offline OSV matching."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from opencode_pipeline.operational_limits import setting

MAX_FILE = setting('v2_ext_dependencies.max_file', 16 * 1024 * 1024)
MAX_ENTRIES = setting('v2_ext_dependencies.max_entries', 100_000)
MAX_FILES = setting('v2_ext_dependencies.max_files', 2_000)
MAX_TOTAL = setting('v2_ext_dependencies.max_total', 64 * 1024 * 1024)
MAX_ROWS = setting('v2_ext_dependencies.max_rows', 100_000)
EXCLUDED = {'node_modules', 'vendor', 'venv', '__pycache__', 'build', 'dist', 'site-packages'}
UNSUPPORTED = {'uv.lock', 'poetry.lock', 'Pipfile', 'Pipfile.lock', 'pdm.lock',
               'yarn.lock', 'pnpm-lock.yaml', 'bun.lock', 'bun.lockb', 'setup.py', 'setup.cfg'}
PYNAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
NPMNAME = re.compile(r'(?:@[a-zA-Z0-9._-]+/)?[a-zA-Z0-9._-]+')
SEMVER = re.compile(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)')
ADVID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')


def read_regular(path: Path, limit: int = MAX_FILE) -> bytes:
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            raise ValueError('not a regular file or size limit exceeded')
        data = handle.read(limit + 1)
        if len(data) > limit:
            raise ValueError('file size limit exceeded')
        return data


def is_manifest(name: str) -> bool:
    return (name in {'pyproject.toml', 'package.json', 'package-lock.json', 'npm-shrinkwrap.json'}
            or (name.startswith(('requirements', 'constraints')) and name.endswith('.txt'))
            or name in UNSUPPORTED)


def normalized(ecosystem: str, name: str) -> str:
    pattern = PYNAME if ecosystem == 'PyPI' else NPMNAME
    if not isinstance(name, str) or not pattern.fullmatch(name) or len(name) > 214:
        raise ValueError('invalid package name')
    return str(canonicalize_name(name)) if ecosystem == 'PyPI' else name


def version_key(ecosystem: str, value: str) -> Any:
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError('invalid version')
    if ecosystem == 'PyPI':
        try:
            return Version(value)
        except InvalidVersion as exc:
            raise ValueError('unsupported version') from exc
    match = SEMVER.fullmatch(value)
    if not match:
        raise ValueError('only stable npm SemVer supported')
    return tuple(int(x) for x in match.groups())


def exact(ecosystem: str, value: str) -> str | None:
    try:
        version_key(ecosystem, value)
    except ValueError:
        return None
    return value


def range_match(ecosystem: str, version: str, r: dict[str, Any]) -> bool | None:
    """Conservative subset: ordered introduced/fixed or last_affected intervals.

    Other OSV range types/events or malformed intervals are inconclusive.
    """
    if r.get('type') != ('ECOSYSTEM' if ecosystem == 'PyPI' else 'SEMVER'):
        return None
    try:
        current = version_key(ecosystem, version)
        events = r['events']
        if not isinstance(events, list) or not events:
            return None
        active = False
        matched = False
        previous = None
        closing_types: set[str] = set()
        for i, event in enumerate(events):
            if not isinstance(event, dict) or len(event) != 1:
                return None
            kind, value = next(iter(event.items()))
            if kind not in {'introduced', 'fixed', 'last_affected'}:
                return None
            if not isinstance(value, str):
                return None
            if kind == 'introduced' and value == '0':
                if i != 0:
                    return None
                point = None
            else:
                point = version_key(ecosystem, value)
                if previous is not None and point <= previous:
                    return None
            if kind == 'introduced':
                if active:
                    return None
                active = True
                start = point
            else:
                if not active:
                    return None
                closing_types.add(kind)
                if len(closing_types) > 1:
                    return None
                matched |= ((start is None or current >= start) and
                            (current < point if kind == 'fixed' else current <= point))
                active = False
            previous = point
        return matched or (active and (start is None or current >= start))
    except (KeyError, ValueError, TypeError):
        return None


def affected_match(ecosystem: str, version: str, affected: dict[str, Any]) -> bool | None:
    uncertain = False
    current = version_key(ecosystem, version)
    versions = affected.get('versions', [])
    ranges = affected.get('ranges', [])
    if not versions and not ranges:
        return None
    for item in versions:
        try:
            if current == version_key(ecosystem, item):
                return True
        except ValueError:
            uncertain = True
    for r in ranges:
        result = range_match(ecosystem, version, r)
        if result is True:
            return True
        if result is None:
            uncertain = True
    return None if uncertain else False


def read_snapshot(path: Path, *, max_file_bytes: int = MAX_FILE) -> tuple[dict[str, Any], dict[tuple[str, str], list[tuple[str, dict[str, Any]]]]]:
    if type(max_file_bytes) is not int or not 1 <= max_file_bytes <= MAX_FILE:
        raise ValueError('invalid snapshot limit')
    raw = read_regular(path, max_file_bytes)
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get('records'), list):
        raise ValueError('invalid snapshot envelope')
    source = data.get('source')
    retrieved = data.get('retrieved_at')
    if not isinstance(source, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._-]{0,199}', source) or not isinstance(retrieved, str):
        raise ValueError('snapshot provenance required')
    date = datetime.fromisoformat(retrieved.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('timezone required in snapshot timestamp')
    indexed: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    seen: set[str] = set()
    for record in data['records']:
        if not isinstance(record, dict):
            raise ValueError('invalid advisory')
        rid = record.get('id')
        if not isinstance(rid, str) or not ADVID.fullmatch(rid) or rid in seen:
            raise ValueError('invalid or duplicate advisory ID')
        seen.add(rid)
        affected = record.get('affected')
        if not isinstance(affected, list):
            raise ValueError('invalid advisory affected field')
        if 'withdrawn' in record:
            withdrawn = record['withdrawn']
            if not isinstance(withdrawn, str) or datetime.fromisoformat(withdrawn.replace('Z', '+00:00')).tzinfo is None:
                raise ValueError('invalid withdrawal timestamp')
            continue
        for entry in affected:
            if not isinstance(entry, dict) or not isinstance(entry.get('package'), dict):
                raise ValueError('invalid affected package')
            package = entry['package']
            ecosystem = package.get('ecosystem')
            if not isinstance(ecosystem, str) or not isinstance(package.get('name'), str):
                raise ValueError('invalid package identity')
            if ecosystem not in {'PyPI', 'npm'}:
                continue
            for field in ('versions', 'ranges'):
                items = entry.get(field, [])
                if not isinstance(items, list) or not all(isinstance(x, str if field == 'versions' else dict) for x in items):
                    raise ValueError('invalid affected version/range list')
            key = (ecosystem, normalized(ecosystem, package['name']))
            indexed.setdefault(key, []).append((rid, entry))
    meta = {'sha256': hashlib.sha256(raw).hexdigest(), 'retrieved_at': date.isoformat(),
            'record_count': len(seen), 'source': source, 'authenticity_verified': False,
            'coverage_verified': False, 'freshness_verified': False}
    return meta, indexed


def scan(root: Path, snapshot: Path | None = None, *, max_file_bytes: int = MAX_FILE,
         max_entries: int = MAX_ENTRIES, max_files: int = MAX_FILES,
         max_total_bytes: int = MAX_TOTAL, max_rows: int = MAX_ROWS) -> dict[str, Any]:
    if any(type(value) is not int or not 1 <= value <= high for value, high in (
            (max_file_bytes, MAX_FILE), (max_entries, MAX_ENTRIES), (max_files, MAX_FILES),
            (max_total_bytes, MAX_TOTAL), (max_rows, MAX_ROWS))):
        raise ValueError('invalid dependency limits')
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError('root must be a real directory')
    rows: list[dict[str, Any]] = []
    issues: list[dict[str, str]] = []
    manifests: list[str] = []
    total_bytes = entries = 0

    def issue(path: str, reason: str) -> None:
        issues.append({'path': path, 'reason': reason})

    def row(path: str, ecosystem: str, name: str, version: str | None,
            evidence: str, conditional: bool = False, scope: str = 'unspecified') -> None:
        if len(rows) >= max_rows:
            raise RuntimeError('dependency row limit exceeded')
        try:
            name = normalized(ecosystem, name)
        except ValueError:
            issue(path, 'invalid_package_name')
            return
        rows.append({'path': path, 'ecosystem': ecosystem, 'name': name, 'version': version,
                     'evidence': evidence, 'conditional': conditional, 'scope': scope})

    def requirement(path: str, line: str, scope: str) -> None:
        try:
            req = Requirement(line)
        except InvalidRequirement:
            issue(path, 'unsupported_requirement')
            return
        specs = list(req.specifier)
        pin = (exact('PyPI', specs[0].version) if not req.url and len(specs) == 1
               and specs[0].operator == '==' else None)
        row(path, 'PyPI', req.name, pin, 'declared_pin' if pin else 'declaration',
            req.marker is not None, scope)
        if req.url:
            issue(path, 'direct_reference_not_resolved')

    def req_list(path: str, values: Any, scope: str) -> None:
        if not isinstance(values, list):
            issue(path, 'unsupported_dependency_group')
            return
        for value in values:
            if isinstance(value, str):
                requirement(path, value, scope)
            else:
                issue(path, 'unsupported_dependency_group_entry')

    def parse(path: str, raw: bytes, name: str) -> None:
        if name.endswith('.txt'):
            logical = re.sub(r'\\\r?\n', ' ', raw.decode('utf-8-sig'))
            for line in logical.splitlines():
                line = re.split(r'\s+#', line.strip(), maxsplit=1)[0].strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('-'):
                    issue(path, 'requirements_directive_not_followed')
                    continue
                line = re.sub(r'\s+--hash(?:=|\s+)\S+', '', line).strip()
                requirement(path, line, 'constraint' if name.startswith('constraints') else 'requirements')
            return
        if name == 'pyproject.toml':
            data = tomllib.loads(raw.decode('utf-8'))
            project = data.get('project', {})
            req_list(path, project.get('dependencies', []), 'runtime')
            if set(project.get('dynamic', [])) & {'dependencies', 'optional-dependencies'}:
                issue(path, 'dynamic_project_dependencies')
            for values in project.get('optional-dependencies', {}).values():
                req_list(path, values, 'optional')
            for values in data.get('dependency-groups', {}).values():
                req_list(path, values, 'group')
            req_list(path, data.get('build-system', {}).get('requires', []), 'build')
            if 'poetry' in data.get('tool', {}):
                issue(path, 'poetry_configuration_not_resolved')
            return
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('invalid manifest')
        if name == 'package.json':
            for group in ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies'):
                values = data.get(group, {})
                if not isinstance(values, dict):
                    issue(path, 'invalid_npm_dependency_group')
                    continue
                for package, spec in sorted(values.items()):
                    pin = exact('npm', spec) if isinstance(spec, str) else None
                    row(path, 'npm', package, pin, 'declared_pin' if pin else 'declaration', scope=group)
            return
        packages = data.get('packages')
        if data.get('lockfileVersion') not in (2, 3) or not isinstance(packages, dict):
            issue(path, 'unsupported_npm_lockfile')
            return
        for location, entry in sorted(packages.items()):
            if not location:
                continue
            if 'node_modules/' not in location or not isinstance(entry, dict):
                issue(path, 'workspace_or_invalid_lock_entry')
                continue
            package = entry.get('name', location.rsplit('node_modules/', 1)[-1])
            value = entry.get('version')
            # Local/git/http tarballs cannot be reliably identified by registry version.
            resolved = entry.get('resolved', '')
            external = (not isinstance(resolved, str) or bool(resolved and not resolved.startswith('https://registry.npmjs.org/')))
            pin = exact('npm', value) if isinstance(value, str) and not entry.get('link') and not external else None
            row(path, 'npm', package, pin, 'lockfile' if pin else 'unresolved_lock_entry',
                bool(entry.get('optional')), 'lockfile')

    def onerror(_: OSError) -> None:
        issue('.', 'directory_unreadable')

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
        entries += len(dirs) + len(files)
        if entries > max_entries:
            raise ValueError('directory inventory limit exceeded')
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in EXCLUDED and not (base/d).is_symlink())
        for name in sorted(files):
            if not is_manifest(name):
                continue
            p = base / name
            path = p.relative_to(root).as_posix()
            manifests.append(path)
            if len(manifests) > max_files:
                raise ValueError('manifest count limit exceeded')
            if name in UNSUPPORTED:
                issue(path, 'unsupported_manifest_format')
                continue
            try:
                raw = read_regular(p, max_file_bytes)
                total_bytes += len(raw)
                if total_bytes > max_total_bytes:
                    raise RuntimeError('manifest byte budget exceeded')
                parse(path, raw, name)
            except (OSError, ValueError, TypeError, AttributeError):
                issue(path, 'manifest_invalid_or_unreadable')
    meta, index = read_snapshot(Path(snapshot), max_file_bytes=max_file_bytes) if snapshot is not None else (None, {})
    findings = []
    match_cache: dict[tuple[str, str, str], tuple[set[str], set[str], dict[str, set[str]]]] = {}
    for item in rows:
        version = item['version']
        if version is None:
            item['status'] = 'unresolved_version'
            continue
        if meta is None:
            item['status'] = 'not_evaluated'
            continue
        cache_key = (item['ecosystem'], item['name'], version)
        if cache_key not in match_cache:
            matched: set[str] = set()
            uncertain: set[str] = set()
            fixes: dict[str, set[str]] = {}
            for rid, affected in index.get(cache_key[:2], []):
                result = affected_match(item['ecosystem'], version, affected)
                if result is True:
                    matched.add(rid)
                    # Candidate fixed boundaries are evidence, not a safe upgrade plan.
                    for r in affected.get('ranges', []):
                        if range_match(item['ecosystem'], version, r) is not True:
                            continue
                        current = version_key(item['ecosystem'], version)
                        for event in r['events']:
                            if 'fixed' in event and version_key(item['ecosystem'], event['fixed']) > current:
                                fixes.setdefault(rid, set()).add(event['fixed'])
                elif result is None:
                    uncertain.add(rid)
            match_cache[cache_key] = (matched, uncertain, fixes)
        matched, uncertain, fixes = match_cache[cache_key]
        item['status'] = 'affected_in_snapshot' if matched else ('inconclusive' if uncertain else 'no_match_in_snapshot')
        item['inconclusive_advisories'] = sorted(uncertain - matched)
        for rid in sorted(matched):
            findings.append({'advisory_id': rid, 'ecosystem': item['ecosystem'], 'name': item['name'],
                             'version': version, 'path': item['path'], 'evidence': item['evidence'],
                             'fixed_boundaries_to_review': sorted(fixes.get(rid, set())),
                             'upgrade_validated': False})
    rows.sort(key=lambda r: (r['path'], r['ecosystem'], r['name'], r['version'] or '', r['scope']))
    return {'schema_version': 1, 'manifests': sorted(manifests), 'dependencies': rows,
            'issues': issues, 'findings': findings, 'snapshot': meta,
            'inventory_complete_for_supported_formats': not issues,
            'installed_environment_verified': False, 'security_qualification_complete': False,
            'counts': {status: sum(r['status'] == status for r in rows) for status in
                       ('affected_in_snapshot', 'inconclusive', 'no_match_in_snapshot', 'not_evaluated', 'unresolved_version')}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('--snapshot', type=Path)
    for name, default in (('max_file_bytes', MAX_FILE), ('max_entries', MAX_ENTRIES), ('max_files', MAX_FILES), ('max_total_bytes', MAX_TOTAL), ('max_rows', MAX_ROWS)):
        parser.add_argument('--' + name.replace('_', '-'), type=int, default=default)
    args = parser.parse_args()
    try:
        result = scan(args.root, args.snapshot, max_file_bytes=args.max_file_bytes, max_entries=args.max_entries, max_files=args.max_files, max_total_bytes=args.max_total_bytes, max_rows=args.max_rows)
    except (ValueError, OSError, RuntimeError):
        parser.exit(2, 'Inventory failed: invalid input or resource limit.\n')
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
