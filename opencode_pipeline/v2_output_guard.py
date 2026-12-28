"""Bounded uncompressed tar validation; never use tarfile.extract/extractall.

Names and metadata are checked, not secret content. No export is applied to Git.
"""
from __future__ import annotations

import hashlib
import io
import tarfile
from dataclasses import dataclass
from pathlib import Path

from opencode_pipeline.operational_limits import setting

from .v2_confinement import canonical_component, classify_name

MAX_ARCHIVE = setting('v2_output_guard.max_archive', 80 * 1024**2)
MAX_FILE = setting('v2_output_guard.max_file', 16 * 1024**2)
MAX_TOTAL = setting('v2_output_guard.max_total', 64 * 1024**2)
MAX_ENTRIES = setting('v2_output_guard.max_entries', 20_000)


@dataclass(frozen=True)
class Entry:
    name: str
    mode: int
    data: bytes | None


def validate_archive(raw: bytes) -> tuple[Entry, ...]:
    if not raw or len(raw) > MAX_ARCHIVE or len(raw) % 512:
        raise ValueError('archive-size')
    entries: dict[str, Entry] = {}
    aliases: dict[tuple[str, ...], str] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as archive:
            for member in archive:
                name = member.name
                if classify_name(name) != 'keep':
                    raise ValueError('forbidden-output-name')
                if len(entries) >= MAX_ENTRIES or name in entries:
                    raise ValueError('duplicate-or-entry-limit')
                parts = name.split('/')
                for i in range(1, len(parts) + 1):
                    key = tuple(canonical_component(p) for p in parts[:i])
                    prefix = '/'.join(parts[:i])
                    if aliases.setdefault(key, prefix) != prefix:
                        raise ValueError('name-alias')
                if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                        or member.linkname or member.sparse is not None or member.pax_headers
                        or member.mode & ~0o777
                        or (member.isfile() and member.mode not in (0o644, 0o755))
                        or not 0 <= member.uid <= 65534 or not 0 <= member.gid <= 65534):
                    raise ValueError('forbidden-output-metadata')
                if not 0 <= member.size <= MAX_FILE or (member.isdir() and member.size):
                    raise ValueError('file-size')
                total += member.size
                if total > MAX_TOTAL:
                    raise ValueError('total-size')
                data = None
                if member.isfile():
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise ValueError('missing-data')
                    with stream:
                        data = stream.read(member.size + 1)
                    if len(data) != member.size:
                        raise ValueError('truncated-file')
                entries[name] = Entry(name, member.mode, data)
            # Reject missing end marker, concatenated archives or hidden trailer.
            if len(raw) - archive.offset < 1024 or any(raw[archive.offset:]):
                raise ValueError('archive-trailer')
    except (tarfile.TarError, OSError, UnicodeError, OverflowError) as exc:
        raise ValueError('archive-invalid') from exc
    for name in entries:
        for parent in Path(name).parents:
            if parent == Path('.'):
                continue
            entry = entries.get(parent.as_posix())
            if entry is not None and entry.data is not None:
                raise ValueError('file-as-parent')
    return tuple(entries.values())


def manifest(entries: tuple[Entry, ...]) -> dict[str, str]:
    return {entry.name: hashlib.sha256(entry.data).hexdigest() for entry in entries if entry.data is not None}


def file_modes(entries: tuple[Entry, ...]) -> dict[str, int]:
    return {entry.name: entry.mode for entry in entries if entry.data is not None}


def inspect_export(raw: bytes, baseline: dict[str, str], *,
                   baseline_modes: dict[str, int] | None = None) -> dict[str, object]:
    try:
        entries = validate_archive(raw)
    except ValueError as exc:
        return {'ok': False, 'findings': [str(exc)], 'production_ready': False}
    current = manifest(entries)
    modes = file_modes(entries)
    if baseline_modes is not None and (set(baseline_modes) != set(baseline)
                                       or any(v not in (0o644, 0o755) for v in baseline_modes.values())):
        return {'ok': False, 'findings': ['invalid-baseline-modes'], 'production_ready': False}
    return {'ok': True, 'findings': [], 'manifest': current,
            'modes': modes, 'mode_comparison_proved': baseline_modes is not None,
            'changed': sorted(k for k, v in current.items() if baseline.get(k) != v
                              or (baseline_modes is not None and baseline_modes.get(k) != modes[k])),
            'removed': sorted(set(baseline) - set(current)),
            'content_secret_scan_proved': False, 'production_ready': False}
