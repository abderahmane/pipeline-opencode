"""Opt-in POSIX backup of quiescent private state; restore never resumes execution."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path
from threading import Lock
from typing import Any

MANIFEST = "backup-manifest.json"
MARKER = "restore-complete.json"
SCHEMA = "v3-backup/1"


def _integer(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 240
        and all(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}", x)
            for x in value.split("/")
        )
        and value.split("/")[0] not in (MANIFEST, MARKER)
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")


@dataclass(frozen=True, slots=True)
class Config:
    enabled: bool = False
    allow_restore: bool = False
    paths: tuple[str, ...] = ()
    interval_seconds: int = 3600
    max_files: int = 256
    max_total_bytes: int = 64 * 1024 * 1024

    def __post_init__(self) -> None:
        if (
            type(self.enabled) is not bool
            or type(self.allow_restore) is not bool
            or (self.allow_restore and not self.enabled)
            or not _integer(self.interval_seconds, 1, 30 * 86400)
            or not _integer(self.max_files, 1, 4096)
            or not _integer(self.max_total_bytes, 1, 256 * 1024 * 1024)
            or not isinstance(self.paths, tuple)
            or len(self.paths) > self.max_files
            or (self.enabled and not self.paths)
            or not all(_name(p) for p in self.paths)
            or len(set(self.paths)) != len(self.paths)
        ):
            raise ValueError("invalid backup configuration")
        names = set(self.paths)
        if any(
            "/".join(p.split("/")[:i]) in names
            for p in names
            for i in range(1, len(p.split("/")))
        ):
            raise ValueError("conflicting backup paths")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("unknown backup configuration")
        values = dict(data)
        if isinstance(values.get("paths"), list):
            values["paths"] = tuple(values["paths"])
        return cls(**values)


def _check_private(st: os.stat_result, *, directory: bool) -> None:
    if (
        not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode))
        or st.st_uid != os.getuid()
        or st.st_mode & 0o077
        or (not directory and st.st_nlink != 1)
    ):
        raise ValueError("unsafe private backup path")


def _root(path: Path) -> Path:
    path = path.absolute()
    if path.resolve(strict=True) != path:
        raise ValueError("noncanonical or symlink root")
    _check_private(path.lstat(), directory=True)
    return path


def _disjoint(a: Path, b: Path) -> None:
    if a == b or a in b.parents or b in a.parents:
        raise ValueError("backup roots must be disjoint")


def _read(root: Path, relative: str, budget: int) -> bytes:
    # Open each component without following symlinks; parent of root is trusted.
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check_private(os.fstat(fd), directory=True)
        parts = relative.split("/")
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            _check_private(os.fstat(fd), directory=True)
        file_fd = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd
        )
        with os.fdopen(file_fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            _check_private(before, directory=False)
            if before.st_size > budget:
                raise ValueError("backup size limit exceeded")
            raw = stream.read(budget + 1)
            after = os.fstat(stream.fileno())
            if (
                len(raw) > budget
                or len(raw) != before.st_size
                or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            ):
                raise ValueError("unstable or oversized backup input")
            _check_private(after, directory=False)
            return raw
    finally:
        os.close(fd)


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_new(path: Path, raw: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


class Backup:
    """Trusted operator supplies quiescence and last successful tick; no background task.

    Private directories and their ancestors must be controlled by the operator.
    Digest is a trusted external receipt, not an archive-provided signature.
    """

    def __init__(self, config: Config, source: Path, store: Path) -> None:
        if not isinstance(config, Config):
            raise ValueError("validated backup configuration required")
        self.config = config
        self.source = Path(source)
        self.store = Path(store)
        self._lock = Lock()

    def tick(
        self, *, now: int, last_success: int | None, quiescent: bool
    ) -> dict[str, Any]:
        cfg = self.config
        if not cfg.enabled:
            return {"status": "disabled"}
        if not _integer(now, 1, 2**53 - 1) or (
            last_success is not None and not _integer(last_success, 1, now)
        ):
            raise ValueError("invalid backup clock")
        if last_success is not None and now - last_success < cfg.interval_seconds:
            return {"status": "not_due"}
        if quiescent is not True:
            raise ValueError("quiescent snapshot required")
        with self._lock:
            source, store = _root(self.source), _root(self.store)
            _disjoint(source, store)
            rows: dict[str, bytes] = {}
            remaining = cfg.max_total_bytes
            for name in sorted(cfg.paths):
                raw = _read(source, name, remaining)
                rows[name] = raw
                remaining -= len(raw)
            manifest = {
                "schema": SCHEMA,
                "created_at": now,
                "files": {
                    name: {"size": len(raw), "sha256": _sha(raw)}
                    for name, raw in rows.items()
                },
            }
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as archive:
                archive.writestr(MANIFEST, _json(manifest))
                for name, raw in rows.items():
                    archive.writestr(name, raw)
            raw = buf.getvalue()
            name = f"backup-{now}-{uuid.uuid4().hex}.zip"
            fd, tmp = tempfile.mkstemp(prefix=".backup-", dir=store)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                # Same-filesystem atomic no-replace publication.
                os.link(tmp, store / name, follow_symlinks=False)
                Path(tmp).unlink()
                _sync_dir(store)
            finally:
                Path(tmp).unlink(missing_ok=True)
            return {
                "status": "saved",
                "archive": name,
                "sha256": _sha(raw),
                "files": len(rows),
                "bytes": cfg.max_total_bytes - remaining,
                "last_success": now,
                "resume_authorized": False,
            }

    def restore(
        self, archive: Path, expected_sha256: str, target: Path
    ) -> dict[str, Any]:
        cfg = self.config
        if not cfg.enabled:
            return {"status": "disabled"}
        if not cfg.allow_restore:
            return {"status": "restore_disabled"}
        if not isinstance(expected_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", expected_sha256
        ):
            raise ValueError("trusted archive digest required")
        with self._lock:
            source = self.source.absolute()
            if source.resolve() != source:
                raise ValueError("noncanonical or symlink source")
            store, target = _root(self.store), _root(Path(target))
            _disjoint(source, target)
            _disjoint(store, target)
            _disjoint(source, store)
            archive = Path(archive).absolute()
            if archive.parent != store or not re.fullmatch(
                r"backup-[0-9]+-[0-9a-f]{32}\.zip", archive.name
            ):
                raise ValueError("archive must be in configured store")
            # Stored ZIP with bounded metadata overhead; no compressed payload accepted.
            raw = _read(
                store,
                archive.name,
                cfg.max_total_bytes + (cfg.max_files + 1) * 2048 + 65536,
            )
            if not hmac.compare_digest(_sha(raw), expected_sha256):
                raise ValueError("archive digest mismatch")
            rows = self._verify(raw)
            directory = Path(tempfile.mkdtemp(prefix="restore-", dir=target))
            try:
                for name, data in rows.items():
                    path = directory / name
                    parent = directory
                    for component in name.split("/")[:-1]:
                        parent = parent / component
                        parent.mkdir(mode=0o700, exist_ok=True)
                    _write_new(path, data)
                # A marker is written only after every payload has been synced.
                for folder, _, _ in os.walk(directory, topdown=False):
                    _sync_dir(Path(folder))
                _write_new(
                    directory / MARKER,
                    _json(
                        {
                            "schema": SCHEMA,
                            "archive_sha256": expected_sha256,
                            "files": len(rows),
                            "resume_authorized": False,
                        }
                    ),
                )
                _sync_dir(directory)
                _sync_dir(target)
            except BaseException:
                shutil.rmtree(directory)
                raise
            return {
                "status": "restored_for_review",
                "directory": directory.name,
                "files": len(rows),
                "archive_sha256": expected_sha256,
                "resume_authorized": False,
            }

    def _verify(self, raw: bytes) -> dict[str, bytes]:
        cfg = self.config
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                infos = archive.infolist()
                expected = {MANIFEST, *cfg.paths}
                if (
                    len(infos) != len(expected)
                    or {i.filename for i in infos} != expected
                    or any(
                        i.compress_type != zipfile.ZIP_STORED
                        or i.flag_bits & 1
                        or i.is_dir()
                        or stat.S_IFMT(i.external_attr >> 16) not in (0, stat.S_IFREG)
                        or i.compress_size != i.file_size
                        for i in infos
                    )
                ):
                    raise ValueError("unexpected backup entries")
                if (
                    sum(i.file_size for i in infos if i.filename != MANIFEST)
                    > cfg.max_total_bytes
                    or archive.getinfo(MANIFEST).file_size > (cfg.max_files + 1) * 512
                ):
                    raise ValueError("archive size limit exceeded")
                manifest = json.loads(archive.read(MANIFEST))
                if (
                    not isinstance(manifest, dict)
                    or set(manifest) != {"schema", "created_at", "files"}
                    or manifest["schema"] != SCHEMA
                    or not _integer(manifest["created_at"], 1, 2**53 - 1)
                    or not isinstance(manifest["files"], dict)
                    or set(manifest["files"]) != set(cfg.paths)
                ):
                    raise ValueError("invalid backup manifest")
                rows = {}
                for name in cfg.paths:
                    data = archive.read(name)
                    if manifest["files"][name] != {
                        "size": len(data),
                        "sha256": _sha(data),
                    }:
                        raise ValueError("backup member digest mismatch")
                    rows[name] = data
                return rows
        except (
            zipfile.BadZipFile,
            UnicodeError,
            json.JSONDecodeError,
            RuntimeError,
        ) as exc:
            raise ValueError("invalid backup archive") from exc
