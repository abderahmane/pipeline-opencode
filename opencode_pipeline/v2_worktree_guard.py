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

from opencode_pipeline.operational_limits import setting

MAX_ENTRIES = setting('v2_worktree_guard.max_entries', 200_000)
MAX_DEPTH = setting('v2_worktree_guard.max_depth', 64)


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


def pack_tree(root: Path, *, exclude_generated: bool = False) -> tuple[bytes, dict[str, Any]]:
    """Copy a trusted staging root using opened descriptors, no path re-open.

    Reject links, mutation, aliases and special files; exclude secret names and
    .git. Content scanning is a separate required gate, not proved here.
    """
    import io
    import tarfile

    from .v2_confinement import STAGING_EXCLUSIONS, canonical_component, classify_name
    from .v2_output_guard import (
        MAX_ARCHIVE,
        MAX_ENTRIES,
        MAX_FILE,
        MAX_TOTAL,
        file_modes,
        manifest,
        validate_archive,
    )

    total = 0
    count = 0
    excluded = 0
    output = io.BytesIO()
    root = root.absolute()
    if '..' in root.parts:
        raise ValueError('root-alias')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    # Open every ancestor without following links. Trusted host must still
    # control the staging root and parent namespace throughout handoff.
    fd = os.open(root.anchor, flags)
    try:
        for part in root.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        dev = os.fstat(fd).st_dev
        with tarfile.open(fileobj=output, mode='w:', format=tarfile.USTAR_FORMAT) as archive:
            def walk(directory: int, prefix: str, depth: int) -> None:
                nonlocal total, count, excluded
                if depth > MAX_DEPTH:
                    raise ValueError('tree-depth-limit')
                before = os.fstat(directory)
                names = sorted(os.listdir(directory))
                seen: set[str] = set()
                for name in names:
                    count += 1
                    if count > MAX_ENTRIES:
                        raise ValueError('tree-entry-limit')
                    key = canonical_component(name)
                    if key in seen:
                        raise ValueError('name-alias')
                    seen.add(key)
                    path = f'{prefix}/{name}' if prefix else name
                    classification = classify_name(path)
                    if classification == 'exclude' or (exclude_generated and key in STAGING_EXCLUSIONS):
                        excluded += 1
                        continue
                    if classification != 'keep':
                        raise ValueError('invalid-name')
                    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if info.st_dev != dev or info.st_mode & 0o7000:
                        raise ValueError('foreign-or-special-mode')
                    item = tarfile.TarInfo(path)
                    item.mode = stat.S_IMODE(info.st_mode) & 0o777
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(name, flags, dir_fd=directory)
                        try:
                            if identity(info) != identity(os.fstat(child)):
                                raise ValueError('tree-changed')
                            item.type = tarfile.DIRTYPE
                            archive.addfile(item)
                            walk(child, path, depth + 1)
                        finally:
                            os.close(child)
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        if item.mode not in (0o644, 0o755):
                            raise ValueError('unsupported-file-mode')
                        if info.st_size > MAX_FILE or total + info.st_size > MAX_TOTAL:
                            raise ValueError('file-size')
                        child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                        with os.fdopen(child, 'rb') as stream:
                            if identity(info) != identity(os.fstat(stream.fileno())):
                                raise ValueError('tree-changed')
                            item.size = info.st_size
                            archive.addfile(item, stream)
                            if identity(info) != identity(os.fstat(stream.fileno())):
                                raise ValueError('tree-changed')
                        total += info.st_size
                    else:
                        raise ValueError('link-or-special-node')
                    if identity(info) != identity(os.stat(name, dir_fd=directory, follow_symlinks=False)):
                        raise ValueError('tree-changed')
                    if output.tell() > MAX_ARCHIVE:
                        raise ValueError('archive-size')
                if identity(before) != identity(os.fstat(directory)):
                    raise ValueError('tree-changed')
            walk(fd, '', 0)
    finally:
        os.close(fd)
    raw = output.getvalue()
    entries = validate_archive(raw)
    return raw, {'schema': 'v2-staging/1', 'manifest': manifest(entries), 'modes': file_modes(entries), 'excluded_count': excluded,
                 'content_secret_scan_proved': False, 'runtime_confinement_proved': False}
