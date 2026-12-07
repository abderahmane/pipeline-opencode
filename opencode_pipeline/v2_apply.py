"""Apply only verified changes to a private, disposable worktree. No Git operations."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

from .v2_output_guard import inspect_export, validate_archive
from .v2_worktree_guard import pack_tree


def apply_verified(root: Path, raw: bytes, baseline: dict[str, Any]) -> None:
    _, current = pack_tree(root, exclude_generated=True)
    if any(current[k] != baseline[k] for k in ('manifest', 'modes')):
        raise ValueError('worktree-changed-before-apply')
    result = inspect_export(raw, baseline['manifest'], baseline_modes=baseline['modes'])
    if result['ok'] is not True:
        raise ValueError('output-not-verified')
    entries = {e.name: e for e in validate_archive(raw) if e.data is not None}
    changed = result['changed']
    removed = result['removed']
    if not isinstance(changed, list) or not isinstance(removed, list):
        raise ValueError('output-shape')
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    base = os.open(root, flags)
    try:
        for name in [*removed, *changed]:
            parts = name.split('/')
            fd = os.dup(base)
            try:
                for part in parts[:-1]:
                    if name in changed:
                        try:
                            os.mkdir(part, mode=0o700, dir_fd=fd)
                        except FileExistsError:
                            pass
                    nxt = os.open(part, flags, dir_fd=fd)
                    os.close(fd)
                    fd = nxt
                if name in removed:
                    os.unlink(parts[-1], dir_fd=fd)
                else:
                    entry = entries[name]
                    temp = '.pl2-' + secrets.token_hex(12)
                    try:
                        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd), 'wb') as stream:
                            assert entry.data is not None
                            stream.write(entry.data)
                            os.fchmod(stream.fileno(), entry.mode)
                            stream.flush()
                            os.fsync(stream.fileno())
                        os.replace(temp, parts[-1], src_dir_fd=fd, dst_dir_fd=fd)
                    finally:
                        try:
                            os.unlink(temp, dir_fd=fd)
                        except FileNotFoundError:
                            pass
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        os.close(base)
    _, final = pack_tree(root, exclude_generated=True)
    if final['manifest'] != result['manifest'] or final['modes'] != result['modes']:
        raise ValueError('apply-postcondition')
