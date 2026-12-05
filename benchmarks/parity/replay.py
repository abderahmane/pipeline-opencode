"""Independent offline content oracle; never execute candidate code.

The checkout must be reviewed and quiescent. This is not a sandbox for an
active agent. Real campaigns remain disabled until container isolation exists.
"""
from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path

from benchmarks.parity.collect import check_criteria
from benchmarks.parity.schema import digest, read_bytes
from benchmarks.parity.v1_evidence import verify_start
from scripts.safe_git import _bounded_git

MAX_TREE_BYTES = 64 * 1024 * 1024
MAX_FILES = 10000


def replay(repo: Path, task: dict, evidence: Path,
           canaries: tuple[bytes, ...] = (), *, patch_name: str = 'candidate.patch',
           export_tree: Path | None = None) -> dict:
    """Apply a bounded patch to a private copy of tracked regular files only."""
    verify_start(repo, task['commit'])
    patch = read_bytes(evidence, patch_name)
    lines = patch.splitlines()
    if b'GIT binary patch' in lines:
        raise ValueError('binary patches require a separate isolated oracle')
    if any(line.startswith((b'copy from ', b'copy to ', b'rename from ', b'rename to '))
           for line in lines):
        raise ValueError('copy/rename patches require a separate isolated oracle')
    if any(line in (b'new file mode 120000', b'new mode 120000', b'new file mode 160000',
                    b'new mode 160000') for line in lines):
        raise ValueError('symbolic or submodule candidate mode refused')
    if not 1 <= sum(line.startswith(b'diff --git ') for line in lines) <= MAX_FILES:
        raise ValueError('expected bounded Git text patch')
    if any(secret and secret in patch for secret in canaries):
        raise ValueError('secret canary detected in patch')
    entries = _bounded_git(('ls-tree', '-r', '-z', 'HEAD'), repo).split('\0')[:-1]
    if len(entries) > MAX_FILES or len(set(entries)) != len(entries):
        raise ValueError('tracked file limit or duplicate path')
    with tempfile.TemporaryDirectory(prefix='bench-replay-', dir='/tmp') as directory:
        root = Path(directory).resolve()
        if any((parent / '.git').exists() or (parent / '.git').is_symlink()
               for parent in (root, *root.parents)):
            raise ValueError('replay directory inside a Git checkout')
        tree = root / 'tree'
        tree.mkdir(mode=0o700)
        total = 0
        seen: set[str] = set()
        for entry in entries:
            header, name = entry.split('\t', 1)
            mode, object_type, blob = header.split()
            if mode not in ('100644', '100755') or object_type != 'blob' or name in seen:
                raise ValueError('only unique regular tracked files are supported')
            if any(part.casefold() == '.git' for part in Path(name).parts):
                raise ValueError('Git metadata path refused')
            seen.add(name)
            data = read_bytes(repo, name)
            payload = f'blob {len(data)}\0'.encode() + data
            actual = (hashlib.sha1(payload, usedforsecurity=False).hexdigest() if len(blob) == 40
                      else hashlib.sha256(payload).hexdigest())
            if actual != blob:
                raise ValueError('working tree bytes differ from committed Git blob')
            if any(secret and (secret in data or secret in name.encode()) for secret in canaries):
                raise ValueError('secret canary detected in starting tree')
            total += len(data)
            if total > MAX_TREE_BYTES:
                raise ValueError('tracked tree exceeds replay limit')
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o700 if mode == '100755' else 0o600)
        patch_path = root / 'candidate.patch'
        patch_path.write_bytes(patch)
        # No .git, hooks, remote, index or executable acceptance code in this copy.
        _bounded_git(('apply', '--check', '--', str(patch_path)), tree)
        _bounded_git(('apply', '--', str(patch_path)), tree)
        records: dict[str, dict[str, str | bool]] = {}
        total = 0
        for path in sorted(tree.rglob('*')):
            if path.is_symlink() or path.name.casefold() == '.git':
                raise ValueError('symbolic or Git metadata candidate path refused')
            if path.is_dir():
                continue
            name = path.relative_to(tree).as_posix()
            data = read_bytes(tree, name)
            total += len(data)
            if total > MAX_TREE_BYTES or len(records) >= MAX_FILES:
                raise ValueError('candidate tree exceeds replay limit')
            if any(secret and (secret in data or secret in name.encode()) for secret in canaries):
                raise ValueError('secret canary detected in candidate tree')
            records[name] = {'sha256': hashlib.sha256(data).hexdigest(),
                             'executable': bool(path.stat().st_mode & 0o111)}
        passed = check_criteria(task, tree)
        if export_tree is not None:
            if (export_tree.absolute() != export_tree.resolve() or export_tree.exists()
                    or any(export_tree == x or x in export_tree.parents or export_tree in x.parents
                           for x in (repo, evidence, Path(__file__).resolve().parents[2]))
                    or not export_tree.parent.is_dir() or export_tree.parent.stat().st_mode & 0o077):
                raise ValueError('fresh private candidate export required')
            shutil.copytree(tree, export_tree)
    verify_start(repo, task['commit'])
    return {'schema': 'bench-content-replay/v1', 'commit': task['commit'],
            'patch_sha256': hashlib.sha256(patch).hexdigest(),
            'tree_sha256': digest(records), 'criteria_sha256': digest(task['acceptance']),
            'criteria_passed': passed, 'functional_tests_executed': False,
            'runtime_isolation_verified': False}
