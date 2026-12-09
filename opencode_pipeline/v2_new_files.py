"""Explicit, bounded additions through host-created edit-only placeholders.

The agent gets no `write`/shell permission. The original Git baseline remains
unchanged. Every new file must be named by the trusted operator, not the issue.
"""
from __future__ import annotations

import hashlib
import io
import re
import tarfile
from pathlib import PurePosixPath

from .v2_confinement import classify_name, canonical_component
from .v2_output_guard import MAX_ARCHIVE, MAX_ENTRIES, Entry, validate_archive
from .v2_test_profiles import protected_edit

PLACEHOLDER = b'OPENCODE_V2_OPERATOR_PLACEHOLDER_REPLACE_ENTIRE_CONTENT\n'
PLACEHOLDER_SHA = hashlib.sha256(PLACEHOLDER).hexdigest()
EMPTY_SHA = hashlib.sha256(b'').hexdigest()
EXTENSIONS = frozenset({'.py', '.js', '.mjs', '.cjs', '.ts', '.tsx', '.jsx', '.java', '.kt', '.dart',
                       '.php', '.cs', '.fs', '.go', '.rs', '.rb', '.md', '.rst', '.txt', '.html', '.css',
                       '.scss', '.vue', '.svelte', '.c', '.cpp', '.h', '.hpp'})


def is_test_addition(path: str) -> bool:
    """Only conventional standalone test files, never test configuration."""
    name = PurePosixPath(path).name.casefold()
    return (name.startswith('test_') and name.endswith('.py')
            or name.endswith(('_test.py', '_test.go', '_test.dart', '_test.rb', '_spec.rb', '.test.js',
                              '.test.ts', '.spec.js', '.spec.ts', '.test.mjs', '.test.cjs', '.spec.mjs',
                              '.spec.cjs', '.test.jsx', '.test.tsx', '.spec.jsx', '.spec.tsx', 'test.java',
                              'test.kt', 'test.php', 'test.cs', 'tests.cs'))
            or (name.startswith('test') and name.endswith('.php')))


def validate_new_paths(paths: tuple[str, ...], original: set[str]) -> None:
    if len(paths) != len(set(paths)):
        raise ValueError('v2-new-file-duplicate')
    # Use the archive's existing capacity instead of a second arbitrary cap.
    if len(original) + len(paths) > MAX_ENTRIES:
        raise ValueError('v2-new-file-archive-limit')
    # Detect case/Unicode aliases, including parent directories, against the
    # actual admitted tree. validate_archive repeats this on the final tar.
    def canonical(name: str) -> tuple[str, ...]:
        return tuple(canonical_component(p) for p in name.split('/'))
    seen = {canonical(p): p for p in original}
    prefixes: dict[tuple[str, ...], str] = {}
    for name in original:
        parts = name.split('/')
        for i in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:i])
            prefixes.setdefault(canonical(prefix), prefix)
    for path in paths:
        parts = path.split('/')
        if (classify_name(path) != 'keep' or len(path.encode()) > 512
                or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', p) for p in parts)
                or PurePosixPath(path).suffix.casefold() not in EXTENSIONS
                or any(p.startswith('.') for p in parts)
                or any(p.casefold() in {'opencode.json', 'opencode.jsonc', 'node_modules', 'vendor', 'build', 'dist', 'target', 'coverage', 'gradle', 'node_modules', 'vendor'} for p in parts)
                or (protected_edit(path) and not is_test_addition(path))
                or PurePosixPath(path).name.casefold() in {'__init__.py', 'conftest.py', 'sitecustomize.py', 'usercustomize.py', 'pytest.py', 'unittest.py'}):
            raise ValueError('v2-new-file-path-refused')
        key = canonical(path)
        if any(key[:len(old)] == old or old[:len(key)] == key for old in seen):
            raise ValueError('v2-new-file-already-exists-or-conflicts')
        for i in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:i])
            if prefixes.setdefault(canonical(prefix), prefix) != prefix:
                raise ValueError('v2-new-file-parent-alias')
        seen[key] = path


def archive_entries(entries: tuple[Entry, ...]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:', format=tarfile.USTAR_FORMAT) as tar:
        for entry in entries:
            info = tarfile.TarInfo(entry.name)
            info.mode = entry.mode
            if entry.data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(entry.data)
                tar.addfile(info, io.BytesIO(entry.data))
    raw = buf.getvalue()
    if len(raw) > MAX_ARCHIVE:
        raise ValueError('v2-new-file-archive-limit')
    validate_archive(raw)
    return raw


def seeded_archive(raw: bytes, paths: tuple[str, ...]) -> bytes:
    if not paths:
        return raw
    entries = validate_archive(raw)
    validate_new_paths(paths, {e.name for e in entries if e.data is not None})
    return archive_entries(entries + tuple(Entry(path, 0o644, PLACEHOLDER) for path in paths))


def without_new_tests(raw: bytes, paths: tuple[str, ...]) -> bytes:
    remove = {p for p in paths if is_test_addition(p)}
    if not remove:
        return raw
    return archive_entries(tuple(e for e in validate_archive(raw) if e.name not in remove))


def native_candidate_changes(guard: dict, original: dict[str, str], modes: dict[str, int], *, profile: str | None = None) -> tuple[str, ...]:
    """Validate an operational native export without a guessed path allowlist.

    The existing test/build entrypoints stay protected. New ordinary files and
    standalone tests are discovered from the verified archive, not placeholders.
    """
    if guard.get('ok') is not True or guard.get('removed') or not guard.get('changed'):
        raise ValueError('native-candidate-scope')
    current = guard['manifest']
    current_modes = guard['modes']
    added = tuple(sorted(set(current) - set(original)))
    for name in guard['changed']:
        parts = tuple(canonical_component(p) for p in name.split('/'))
        if (classify_name(name) != 'keep'
                or any(p in {'.opencode', 'opencode.json', 'opencode.jsonc', '.mcp.json',
                             'node_modules', 'vendor', 'dist', 'build', 'target', 'coverage'} for p in parts)
                or (protected_edit(name) and (name in original or not is_test_addition(name)))
                or (name not in original and parts[-1] in {'conftest.py', 'sitecustomize.py', 'usercustomize.py', 'pytest.py', 'unittest.py'})):
            raise ValueError('native-candidate-scope')
    if any(current_modes.get(name) != mode for name, mode in modes.items()):
        raise ValueError('native-candidate-mode')
    if any(current_modes[name] not in (0o644, 0o755) for name in added):
        raise ValueError('native-candidate-mode')
    if profile is not None:
        from .v2_test_profiles import validate_profile_scope
        validate_profile_scope(profile, tuple(guard['changed']))
    return added
