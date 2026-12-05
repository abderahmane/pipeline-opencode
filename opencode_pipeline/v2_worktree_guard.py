"""V2-only inspection of a *quiescent*, trusted staging tree before admission.

No symlink is traversed. Regular files with multiple hard links, foreign
filesystems and special nodes are refused, not silently copied or removed.
This is an inventory check, not a runtime sandbox or a mount attestation.
The trusted host must prevent concurrent mutation until handoff and must
provide an independent confinement boundary during execution.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

MAX_ENTRIES = 200_000
MAX_DEPTH = 64


def identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def inspect_tree(root: Path, *, max_entries: int = MAX_ENTRIES,
                 max_depth: int = MAX_DEPTH) -> dict[str, Any]:
    counts = {'directories': 0, 'regular_files': 0, 'entries': 0}
    findings: set[str] = set()
    report: dict[str, Any] = {'schema': 'v2-worktree-links/1', 'ok': False,
                              'counts': counts, 'findings': [],
                              'scope': 'quiescent-staging-inventory-only',
                              'runtime_confinement_proved': False}

    def walk(fd: int, dev: int, depth: int) -> None:
        before = os.fstat(fd)
        counts['directories'] += 1
        if depth > max_depth:
            raise ValueError('tree-depth-limit')
        with os.scandir(fd) as entries:
            for entry in entries:
                counts['entries'] += 1
                if counts['entries'] > max_entries:
                    raise ValueError('tree-entry-limit')
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    findings.add('symbolic-link')
                elif info.st_dev != dev:
                    findings.add('foreign-filesystem')
                elif stat.S_ISREG(info.st_mode):
                    counts['regular_files'] += 1
                    if info.st_nlink != 1:
                        findings.add('hard-linked-file')
                elif stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    dir_fd=fd)
                    try:
                        if identity(os.fstat(child)) != identity(info):
                            raise ValueError('tree-changed')
                        walk(child, dev, depth + 1)
                    finally:
                        os.close(child)
                else:
                    findings.add('special-node')
                if identity(os.stat(entry.name, dir_fd=fd, follow_symlinks=False)) != identity(info):
                    raise ValueError('tree-changed')
        if identity(os.fstat(fd)) != identity(before):
            raise ValueError('tree-changed')

    try:
        if max_entries < 1 or max_depth < 0:
            raise ValueError('invalid-inventory-limit')
        if not hasattr(os, 'O_NOFOLLOW') or not hasattr(os, 'O_DIRECTORY'):
            raise ValueError('no-nofollow-support')
        # No normalization of a symbolic ancestor or dot-dot path is accepted.
        if root.resolve(strict=True) != root.absolute() or root.is_symlink():
            raise ValueError('root-alias')
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if identity(root.lstat()) != identity(info):
                raise ValueError('tree-changed')
            walk(fd, info.st_dev, 0)
            if identity(root.lstat()) != identity(info):
                raise ValueError('tree-changed')
        finally:
            os.close(fd)
    except ValueError as exc:
        findings.add(str(exc))
    except (OSError, RuntimeError, NotImplementedError, TypeError):
        findings.add('inventory-unavailable-or-changed')
    report['findings'] = sorted(findings)
    report['ok'] = not findings
    return report
