"""Derive a bounded edit-only scope from the pinned repository inventory.

Issue text can suggest a test addition, never grant permissions. The host
selects exact paths; all existing sandbox and publication checks still apply.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

from opencode_pipeline.operational_limits import setting

from .v2_confinement import classify_name
from .v2_new_files import EXTENSIONS, is_test_addition, validate_new_paths
from .v2_test_profiles import protected_edit, validate_profile_scope

# Match the existing native edit policy size, never silently truncate a scope.
MAX_SCOPE_BYTES = setting('v2_auto_scope.max_scope_bytes', 16000)
SAFE_PART = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z')
EXCLUDED = {'node_modules', 'vendor', 'build', 'dist', 'target', 'coverage', 'opencode.json',
            'opencode.jsonc', 'sitecustomize.py', 'usercustomize.py', 'pytest.py', 'unittest.py'}
ADD_PATH = re.compile(r'\b(?:ajout(?:e[rz]?|er|ons)?|cr[ée](?:e[rz]?|er|ons)?|[ée]cri(?:s|re|vez)|add|create|write)\b[^`\n.!?;]{0,100}`([^`\n]+)`', re.IGNORECASE)
ADD_TEST = re.compile(r'\b(?:ajout(?:e[rz]?|er|ons)?|cr[ée](?:e[rz]?|er|ons)?|[ée]cri(?:s|re|vez)|add|create|write|implement)\b[^\n.!?;]{0,100}\b(?:tests?|specs?)\b', re.IGNORECASE)


def eligible(path: str, mode: int, profile: str) -> bool:
    parts = path.split('/')
    if (mode != 0o644 or classify_name(path) != 'keep' or protected_edit(path)
            or any(not SAFE_PART.fullmatch(p) or p.casefold() in EXCLUDED for p in parts)
            or PurePosixPath(path).suffix.casefold() not in EXTENSIONS):
        return False
    try:
        validate_profile_scope(profile, (path,))
    except ValueError:
        return False
    return True


def test_candidate(files: set[str], profile: str, iid: int) -> tuple[str, ...]:
    """One conventional test path; prefer existing naming and directories."""
    existing = sorted(p for p in files if is_test_addition(p))
    base = f'issue_{iid}'
    candidates: list[str] = []
    suffixes = {
        'node': ('.test.js', '.test.ts', '.test.mjs', '.test.cjs', '.spec.js', '.spec.ts', '.spec.mjs', '.spec.cjs', '.test.jsx', '.test.tsx', '.spec.jsx', '.spec.tsx'),
        'node-native': ('.test.js', '.test.mjs', '.test.cjs'), 'angular': ('.spec.ts',),
        'go': ('_test.go',), 'flutter': ('_test.dart',), 'ruby': ('_spec.rb', '_test.rb'),
        'spring': ('Test.java',), 'gradle': ('Test.java', 'Test.kt'), 'dotnet': ('Test.cs', 'Tests.cs'), 'php': ('Test.php',),
    }
    if profile.startswith('python-'):
        for p in existing:
            pp = PurePosixPath(p)
            if pp.suffix == '.py' and (profile != 'python-unittest' or p.startswith('tests/')):
                candidates.append(str(pp.parent / ('test_' + base + '.py')))
        candidates.append('tests/test_' + base + '.py')
    elif profile in suffixes:
        for p in existing:
            pp = PurePosixPath(p)
            for suffix in suffixes[profile]:
                if pp.name.casefold().endswith(suffix.casefold()):
                    stem = 'Issue' + str(iid) if suffix.startswith(('Test', 'Tests')) else base
                    candidates.append(str(pp.parent / (stem + suffix)))
                    break
        if profile in ('node', 'node-native'):
            # Prefer the source language when no existing test convention is known.
            extension = '.ts' if profile == 'node' and any(p.endswith('.ts') for p in files) else '.js'
            candidates.append('tests/' + base + '.test' + extension)
        elif profile == 'angular':
            candidates.append('src/app/' + base + '.spec.ts')
        elif profile == 'go':
            candidates.extend(str(PurePosixPath(p).parent / (base + '_test.go')) for p in sorted(files)
                              if p.endswith('.go') and not p.endswith('_test.go'))
        elif profile == 'flutter':
            candidates.append('test/' + base + '_test.dart')
        elif profile == 'ruby':
            candidates.append('spec/' + base + '_spec.rb')
        elif profile == 'php':
            candidates.append(f'tests/Issue{iid}Test.php')
        elif profile == 'spring':
            candidates.append(f'src/test/java/Issue{iid}Test.java')
        # No guessed test project for .NET/Gradle: existing convention required.
    for candidate in dict.fromkeys(candidates):
        try:
            validate_new_paths((candidate,), files)
            validate_profile_scope(profile, (candidate,))
        except ValueError:
            continue
        return (candidate,)
    return ()


def derive(files: dict[str, int], profile: str, iid: int, prompt: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    paths = tuple(sorted(p for p, mode in files.items() if eligible(p, mode, profile)))
    # Explicitly named new paths in a creation request are suggestions,
    # subject to exactly the same host validation as automatic test paths.
    new = tuple(dict.fromkeys(m.group(1) for m in ADD_PATH.finditer(prompt)
                              if m.group(1) not in files
                              and PurePosixPath(m.group(1)).suffix.casefold() in EXTENSIONS))
    validate_new_paths(new, set(files))
    validate_profile_scope(profile, new)
    if ADD_TEST.search(prompt) and not any(is_test_addition(p) for p in new):
        test = test_candidate(set(files) | set(new), profile, iid)
        if not test:
            raise ValueError('automatic-test-addition-path-unavailable')
        new += test
    validate_new_paths(new, set(files))
    if not paths and not new:
        raise ValueError('automatic-edit-scope-empty')
    if sum(len(p.encode('utf-8')) for p in (*paths, *new)) > MAX_SCOPE_BYTES:
        raise ValueError('automatic-edit-scope-too-large')
    return paths, new
