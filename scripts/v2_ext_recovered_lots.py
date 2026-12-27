"""Reconstruction V2.8–V2.14 from operator functional notes, not original sources.

All interfaces are opt-in, local, non-dispatching. The trusted caller supplies
provenance, authorizations and an isolated workspace. No production admission.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import Any, cast

from opencode_pipeline.git_ops import assert_safe_git_config, substitution_git_detectee
from opencode_pipeline.v2_confinement import classify_name
from opencode_pipeline.v2_docker import bounded
from opencode_pipeline.v2_real_git import git, inventory
from opencode_pipeline.v2_test_profiles import protected_edit
from scripts import v2_ext_independent_audit as audit_gate
from scripts import v2_ext_performance as performance
from scripts import v2_ext_routing as routing
from scripts import v2_ext_selection as selector

_SWITCHES = ("autocorrect", "catalog", "audit", "ci", "parallel", "memory", "selection")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_SHA = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_SIGNALS = {
    "ruff_i001": r"\bi001\b",
    "ruff_other": r"\bruff\b.*\b(?:error|failed)\b",
    "mypy": r"\bmypy\b|\[arg-type\]|\[no-untyped-def\]",
    "pytest": r"\bpytest\b.*\b(?:failed|error)\b|^failed\s+tests?/",
    "compilation": r"compil(?:ation|e)\s+(?:error|failed)|syntaxerror|build failed",
    "timeout": r"timed?\s*out|timeout|deadline exceeded",
    "platform": r"(?:macos|linux).*(?:incompatib|not supported)|exec format error",
    "integrity": r"(?:v1|v2).*(?:integrity|intégrité|modified|violation)",
    "http_429": r"\b(?:http[ /:]*)?429\b",
    "http_5xx": r"\b(?:http[ /:]*)?50[234]\b",
    "infrastructure": r"runner unavailable|no space left|connection refused|docker daemon",
    "missing_dependency": r"modulenotfounderror|command not found|cannot find module",
}
CATEGORIES = frozenset(_SIGNALS) | {"unknown"}


def _integer(value: Any, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _match(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    autocorrect: bool = False
    catalog: bool = False
    audit: bool = False
    ci: bool = False
    parallel: bool = False
    memory: bool = False
    selection: bool = False
    log_max_bytes: int = 1024 * 1024
    source_max_bytes: int = 256 * 1024
    ruff_timeout_seconds: int = 30
    catalog_max_entries: int = 256
    catalog_max_file_bytes: int = 1024 * 1024
    catalog_permissions: tuple[str, ...] = ("read",)
    audit_count: int = 1
    max_auditors: int = 3
    allow_multiple_audits: bool = False
    git_workers: int = 2
    max_git_workers: int = 4
    max_issues: int = 16
    max_paths_per_issue: int = 128
    max_memory_records: int = 100_000
    sqlite_timeout_ms: int = 5000
    memory_query_limit: int = 50

    def __post_init__(self) -> None:
        if any(
            type(getattr(self, name)) is not bool
            for name in ("enabled", *_SWITCHES, "allow_multiple_audits")
        ):
            raise ValueError("invalid configuration switch")
        if not self.enabled and (
            any(getattr(self, n) for n in _SWITCHES) or self.allow_multiple_audits
        ):
            raise ValueError("central recovered switch disabled")
        for value, low, high in (
            (self.log_max_bytes, 1, 16 * 1024 * 1024),
            (self.source_max_bytes, 1, 1024 * 1024),
            (self.ruff_timeout_seconds, 1, 120),
            (self.catalog_max_entries, 1, 4096),
            (self.catalog_max_file_bytes, 1, 8 * 1024 * 1024),
            (self.max_auditors, 1, 3),
            (self.audit_count, 1, 3),
            (self.git_workers, 1, 4),
            (self.max_git_workers, 1, 4),
            (self.max_issues, 1, 64),
            (self.max_paths_per_issue, 1, 1024),
            (self.max_memory_records, 1, 1_000_000),
            (self.sqlite_timeout_ms, 1, 60000),
            (self.memory_query_limit, 1, 1000),
        ):
            if not _integer(value, low, high):
                raise ValueError("invalid configuration limit")
        if self.audit_count > self.max_auditors or (
            self.audit_count > 1 and not self.allow_multiple_audits
        ):
            raise ValueError("multiple reviews require opt-in")
        if self.git_workers > self.max_git_workers:
            raise ValueError("workers exceed configured cap")
        if (
            not isinstance(self.catalog_permissions, tuple)
            or any(
                x not in ("read", "list", "search") for x in self.catalog_permissions
            )
            or len(set(self.catalog_permissions)) != len(self.catalog_permissions)
        ):
            raise ValueError("unsafe catalog permission")
        if self.autocorrect and not self.ci:
            raise ValueError("autocorrection requires CI diagnosis")

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> Config:
        if not isinstance(value, dict) or set(value) - {f.name for f in fields(cls)}:
            raise ValueError("unknown recovered lot configuration")
        data = dict(value)
        if "catalog_permissions" in data:
            if not isinstance(data["catalog_permissions"], (list, tuple)):
                raise ValueError("invalid permissions")
            data["catalog_permissions"] = tuple(data["catalog_permissions"])
        return cls(**data)


def load_config(path: Path) -> Config:
    """Read a bounded, duplicate-key-rejecting JSON configuration."""
    with path.open("rb") as handle:
        data = performance.parse_input(handle.read(65537), max_bytes=65536)
    return Config.from_mapping(data)


def _on(cfg: Config, name: str) -> bool:
    if not isinstance(cfg, Config):
        raise ValueError("validated configuration required")
    return cfg.enabled and bool(getattr(cfg, name))


def _disabled() -> dict[str, Any]:
    return {"status": "disabled", "production_ready": False, "launch_authorized": False}


def _path(name: Any) -> str:
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 512
        or chr(92) in name
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
    ):
        raise ValueError("invalid relative path")
    p = PurePosixPath(name)
    if (
        p.is_absolute()
        or p.as_posix() != name
        or any(part in (".", "..", ".git") for part in p.parts)
        or not p.parts
    ):
        raise ValueError("invalid relative path")
    return name


def _modifiable(name: str) -> bool:
    p = PurePosixPath(_path(name))
    return not (
        protected_edit(name)
        or classify_name(name) != "keep"
        or any(
            part.casefold() in ("v1", "v2", "legacy")
            or part.casefold().startswith(("v1_", "v2_"))
            for part in p.parts
        )
    )


def diagnose(
    cfg: Config,
    *,
    provider: str,
    expected_commit: str,
    observed_commit: str,
    job: str,
    step: str,
    log: bytes,
) -> dict[str, Any]:
    """V2.11: normalize local log evidence; never output the log or prove cause."""
    if not _on(cfg, "ci"):
        return _disabled()
    if (
        provider not in ("github", "gitlab")
        or not _match(_COMMIT, expected_commit)
        or observed_commit != expected_commit
        or not all(isinstance(x, str) and 1 <= len(x) <= 256 for x in (job, step))
        or type(log) is not bytes
        or not log
        or len(log) > cfg.log_max_bytes
    ):
        raise ValueError("invalid CI evidence or commit")
    content = log.decode("utf-8", errors="replace").lower()
    found = sorted(
        k for k, p in _SIGNALS.items() if re.search(p, content, re.MULTILINE)
    )
    return {
        "schema": "v3-recovered-ci/1",
        "status": "diagnosed",
        "provider": provider,
        "commit": expected_commit,
        "log_sha256": _sha(log),
        "job_sha256": _sha(job.encode()),
        "step_sha256": _sha(step.encode()),
        "signals": found or ["unknown"],
        "cause_proven": False,
        "source_authenticated": False,
        "production_ready": False,
    }


def _import_shape(source: bytes) -> tuple[Counter[tuple[Any, ...]], list[str]]:
    """Only permit reshaping top-level imports; never infer semantic equivalence."""
    tree = ast.parse(source)
    imports: Counter[tuple[Any, ...]] = Counter()
    body: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[(len(body), "import", alias.name, alias.asname)] += 1
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imports[
                    (
                        len(body),
                        "from",
                        node.level,
                        node.module,
                        alias.name,
                        alias.asname,
                    )
                ] += 1
        else:
            body.append(ast.dump(node, include_attributes=False))
    return imports, body


def correction_preview(
    cfg: Config,
    path: str,
    source: bytes,
    diagnosis: dict[str, Any],
    allowed_paths: tuple[str, ...],
    ruff_executable: Path,
) -> dict[str, Any]:
    """V2.8: prepare an I001 diff from stdin in an isolated Ruff invocation."""
    if not _on(cfg, "autocorrect"):
        return _disabled()
    path = _path(path)
    if (
        not isinstance(allowed_paths, tuple)
        or path not in allowed_paths
        or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", path)
        or not path.endswith(".py")
        or not _modifiable(path)
    ):
        raise ValueError("correction outside allowed production source")
    if type(source) is not bytes or not source or len(source) > cfg.source_max_bytes:
        raise ValueError("invalid source size")
    if (
        not isinstance(diagnosis, dict)
        or diagnosis.get("schema") != "v3-recovered-ci/1"
        or diagnosis.get("status") != "diagnosed"
        or not _match(_COMMIT, diagnosis.get("commit"))
        or not _match(_SHA, diagnosis.get("log_sha256"))
    ):
        raise ValueError("CI diagnosis required")
    if diagnosis.get("signals") != ["ruff_i001"]:
        return {"status": "manual_review", "production_ready": False}
    if not source.endswith(b"\n"):
        return {"status": "manual_review", "production_ready": False}
    if (
        not ruff_executable.is_absolute()
        or not ruff_executable.is_file()
        or ruff_executable.resolve() != ruff_executable
    ):
        raise ValueError("trusted Ruff executable required")
    # The caller supplies a trusted, pinned Ruff binary; no project configuration or file is loaded.
    code, fixed = bounded(
        [
            str(ruff_executable),
            "check",
            "--isolated",
            "--no-cache",
            "--select",
            "I001",
            "--fix-only",
            "--stdin-filename",
            path,
            "-",
        ],
        data=source,
        timeout=cfg.ruff_timeout_seconds,
        limit=cfg.source_max_bytes,
    )
    if code or _import_shape(source) != _import_shape(fixed):
        raise ValueError("correction process failed or changed non-import AST")
    patch = "".join(
        difflib.unified_diff(
            source.decode("utf-8").splitlines(keepends=True),
            fixed.decode("utf-8").splitlines(keepends=True),
            fromfile="a/" + path,
            tofile="b/" + path,
        )
    )
    return {
        "status": "preview" if patch else "no_change",
        "patch": patch,
        "source_sha256": _sha(source),
        "candidate_sha256": _sha(fixed),
        "requires_review": True,
        "semantic_equivalence_proven": False,
        "production_ready": False,
        "apply_authorized": False,
    }


_TECH = {
    "pyproject.toml": "python",
    "requirements.txt": "python",
    "package.json": "node",
    "Cargo.toml": "rust",
    "go.mod": "go",
    "pom.xml": "java",
    "build.gradle": "java",
    "pubspec.yaml": "flutter",
    "Dockerfile": "docker",
}


def _version(value: Any) -> tuple[int, int, int]:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", value
    ):
        raise ValueError("invalid OpenCode version")
    a, b, c = value.split(".")
    return int(a), int(b), int(c)


def _catalog_hash(root: Path, name: str, limit: int) -> str:
    p = root / _path(name)
    if p.resolve(strict=True) != p or not p.is_relative_to(root):
        raise ValueError("catalog path alias")
    with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > limit:
            raise ValueError("unsafe catalog file")
        content = f.read(limit + 1)
    if len(content) > limit:
        raise ValueError("catalog size")
    return _sha(content)


def catalog_preview(
    cfg: Config,
    root: Path,
    project_files: tuple[str, ...],
    task: str,
    catalog: list[dict[str, Any]],
    version: str,
) -> dict[str, Any]:
    """V2.9: select pinned local approved catalog entries, no installation."""
    if not _on(cfg, "catalog"):
        return _disabled()
    if (
        not _match(_LABEL, task)
        or not isinstance(catalog, list)
        or len(catalog) > cfg.catalog_max_entries
    ):
        raise ValueError("invalid catalog context")
    if not isinstance(project_files, tuple) or len(project_files) > 200000:
        raise ValueError("invalid project inventory")
    tech = sorted(
        {
            _TECH[PurePosixPath(_path(n)).name]
            for n in project_files
            if PurePosixPath(_path(n)).name in _TECH
        }
    )
    current = _version(version)
    root = root.absolute()
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("trusted catalog directory required")
    eligible: list[dict[str, Any]] = []
    seen: set[str] = set()
    rejected = 0
    for row in catalog:
        if (
            not isinstance(row, dict)
            or set(row)
            != {
                "id",
                "kind",
                "file",
                "sha256",
                "technologies",
                "tasks",
                "permissions",
                "min_version",
                "max_version",
            }
            or not _match(_LABEL, row["id"])
            or row["id"] in seen
            or row["kind"] not in ("skill", "plugin")
            or not _match(_SHA, row["sha256"])
            or any(
                not isinstance(row[k], list)
                or not all(_match(_LABEL, v) for v in row[k])
                for k in ("technologies", "tasks", "permissions")
            )
        ):
            raise ValueError("invalid catalog entry")
        seen.add(row["id"])
        compatible = (
            _version(row["min_version"]) <= current <= _version(row["max_version"])
        )
        if (
            not compatible
            or not set(row["technologies"]).intersection(tech)
            or task not in row["tasks"]
            or not set(row["permissions"]) <= set(cfg.catalog_permissions)
        ):
            rejected += 1
            continue
        try:
            verified = (
                _catalog_hash(root, row["file"], cfg.catalog_max_file_bytes)
                == row["sha256"]
            )
        except (ValueError, OSError):
            verified = False
        if verified:
            eligible.append(
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "sha256": row["sha256"],
                    "permissions": sorted(set(row["permissions"])),
                }
            )
        else:
            rejected += 1
    eligible.sort(key=lambda r: (len(r["permissions"]), r["id"]))
    return {
        "status": "preview",
        "technologies": tech,
        "eligible": eligible,
        "rejected_count": rejected,
        "operator_selection_required": True,
        "installation_authorized": False,
        "production_ready": False,
    }


class AuditBatch:
    """V2.10: independently signed review receipts using V2.27, no dispatch."""

    def __init__(
        self,
        cfg: Config,
        reviewers: list[audit_gate.Config],
        *,
        candidate_sha256: str,
        evidence: dict[str, str],
        now: int,
        approved_extra: bool = False,
        extra_budget: int = 0,
    ) -> None:
        if not _on(cfg, "audit"):
            raise PermissionError("audit batch disabled")
        if cfg.audit_count > 1 and (
            approved_extra is not True
            or not _integer(extra_budget, cfg.audit_count - 1, cfg.max_auditors - 1)
        ):
            raise PermissionError("additional reviews require explicit budget")
        if (
            not isinstance(reviewers, list)
            or len(reviewers) != cfg.audit_count
            or not all(
                isinstance(x, audit_gate.Config) and x.enabled and not x.allow_dispatch
                for x in reviewers
            )
            or len({x.reviewer_id for x in reviewers}) != len(reviewers)
            or len({x.public_key_hex for x in reviewers}) != len(reviewers)
            or len({x.scopes for x in reviewers}) != 1
        ):
            raise ValueError("invalid or duplicate reviewers")
        self._lock = Lock()
        self._candidate = candidate_sha256
        self._evidence = dict(evidence)
        self._controllers = {x.reviewer_id: audit_gate.Controller(x) for x in reviewers}
        self._requests = [
            c.prepare(
                candidate_sha256=self._candidate, evidence=self._evidence, now=now
            )["request"]
            for c in self._controllers.values()
        ]
        self._receipts: dict[str, dict[str, Any]] = {}

    @property
    def requests(self) -> list[dict[str, Any]]:
        return cast(
            list[dict[str, Any]], json.loads(audit_gate.canonical(self._requests))
        )

    def accept(
        self, reviewer: str, report: dict[str, Any], signature: str, *, now: int
    ) -> dict[str, Any]:
        with self._lock:
            if reviewer not in self._controllers or reviewer in self._receipts:
                raise ValueError("unknown or already processed reviewer")
            receipt = self._controllers[reviewer].accept(
                report,
                signature,
                candidate_sha256=self._candidate,
                evidence=self._evidence,
                now=now,
            )
            self._receipts[reviewer] = receipt
            return dict(receipt)

    def status(self) -> dict[str, Any]:
        with self._lock:
            blocked = any(
                r["status"] != "signed_review_pass" for r in self._receipts.values()
            )
            complete = len(self._receipts) == len(self._controllers)
            return {
                "status": "blocked"
                if blocked
                else "signed_reviews_pass"
                if complete
                else "pending",
                "received": len(self._receipts),
                "required": len(self._controllers),
                "independence_proven": False,
                "production_ready": False,
                "release_authorized": False,
            }


@dataclass(frozen=True)
class Issue:
    issue_id: str
    paths: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            not _match(_LABEL, self.issue_id)
            or self.issue_id in (".", "..")
            or not isinstance(self.paths, tuple)
            or not self.paths
        ):
            raise ValueError("invalid issue")
        if len(set(self.paths)) != len(self.paths) or any(
            not _modifiable(n) for n in self.paths
        ):
            raise ValueError("invalid issue scope")


def _private_dir(root: Path) -> Path:
    root = root.absolute()
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("private directory required")
    st = root.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("private directory required")
    return root


def prepare_batch(
    cfg: Config,
    source: Path,
    out: Path,
    commit: str,
    batch_id: str,
    issues: list[Issue],
) -> dict[str, Any]:
    """V2.12: parallel independent local Git preparation, no AI, merge or push."""
    if not _on(cfg, "parallel"):
        return _disabled()
    source = source.absolute()
    out = _private_dir(out)
    if (
        source.resolve(strict=True) != source
        or not source.is_dir()
        or source == out
        or source in out.parents
        or out in source.parents
        or not _match(_COMMIT, commit)
        or not _match(_LABEL, batch_id)
        or not isinstance(issues, list)
        or not 1 <= len(issues) <= cfg.max_issues
        or not all(
            isinstance(i, Issue) and len(i.paths) <= cfg.max_paths_per_issue
            for i in issues
        )
        or len({i.issue_id for i in issues}) != len(issues)
    ):
        raise ValueError("invalid parallel batch")
    paths = [p for i in issues for p in i.paths]
    if len(paths) != len(set(paths)):
        raise ValueError("conflicting issue scopes")
    assert_safe_git_config(source)
    if (
        substitution_git_detectee(source)
        or git(source, "rev-parse", "HEAD").decode().strip() != commit
        or git(source, "status", "--porcelain", "-z")
    ):
        raise ValueError("source must match clean trusted commit")
    files = inventory(source, commit)
    if not set(paths) <= set(files):
        raise ValueError("issue contains unknown paths")
    batch = out / batch_id
    batch.mkdir(
        mode=0o700, exist_ok=False
    )  # persistent reservation; never auto-delete or retry

    def prepare(issue: Issue) -> dict[str, Any]:
        folder = batch / issue.issue_id
        folder.mkdir(mode=0o700)
        try:
            git(folder, "init")
            git(
                folder,
                "-c",
                "protocol.file.allow=always",
                "fetch",
                "--no-tags",
                "--no-recurse-submodules",
                str(source),
                commit,
            )
            if git(folder, "rev-parse", "FETCH_HEAD").decode().strip() != commit:
                raise ValueError("fetch identity mismatch")
            git(folder, "checkout", "--detach", commit)
            if (
                git(folder, "rev-parse", "HEAD").decode().strip() != commit
                or git(folder, "status", "--porcelain", "-z")
                or git(folder, "remote")
            ):
                raise ValueError("isolated checkout mismatch")
            return {"issue_id": issue.issue_id, "status": "prepared", "commit": commit}
        except (OSError, ValueError):
            return {"issue_id": issue.issue_id, "status": "blocked"}

    with ThreadPoolExecutor(max_workers=cfg.git_workers) as executor:
        results = list(executor.map(prepare, issues))
    unchanged = git(source, "rev-parse", "HEAD").decode().strip() == commit and not git(
        source, "status", "--porcelain", "-z"
    )
    complete = unchanged and all(r["status"] == "prepared" for r in results)
    return {
        "status": "prepared" if complete else "blocked",
        "issues": results,
        "source_unchanged": unchanged,
        "launch_authorized": False,
        "production_ready": False,
        "secret_scan_verified": False,
    }


class ErrorMemory:
    """V2.13: private SQLite metadata; no raw logs, patches or automatic reuse."""

    def __init__(self, root: Path, cfg: Config, *, create: bool = False) -> None:
        if not _on(cfg, "memory"):
            raise PermissionError("error memory disabled")
        self.root = _private_dir(root)
        self.path = self.root / "errors.sqlite3"
        self.cfg = cfg
        if type(create) is not bool:
            raise ValueError("invalid initialization")
        if create:
            fd = os.open(
                self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
            os.close(fd)
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if create and version == 0:
                db.execute("""CREATE TABLE errors (
                    project TEXT NOT NULL, event TEXT NOT NULL, commit_id TEXT NOT NULL,
                    category TEXT NOT NULL, correction TEXT, evidence TEXT,
                    PRIMARY KEY(project,event))""")
                db.execute("PRAGMA user_version=1")
            elif version != 1:
                raise ValueError("unknown memory schema")

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        _private_dir(self.root)
        for p in (
            self.path,
            *(Path(str(self.path) + suffix) for suffix in ("-journal", "-wal", "-shm")),
        ):
            try:
                st = p.lstat()
            except FileNotFoundError:
                if p == self.path:
                    raise ValueError("memory missing") from None
                continue
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or st.st_mode & 0o077
                or st.st_nlink != 1
            ):
                raise ValueError("unsafe memory file")
        db = sqlite3.connect(
            self.path.as_uri() + "?mode=rw",
            uri=True,
            timeout=self.cfg.sqlite_timeout_ms / 1000,
            isolation_level=None,
        )
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def record(
        self,
        *,
        project_sha256: str,
        event_sha256: str,
        commit: str,
        category: str,
        correction_sha256: str | None = None,
        evidence_sha256: str | None = None,
        authorized: bool = False,
    ) -> str:
        if authorized is not True:
            raise PermissionError("trusted operator evidence required")
        if (
            not all(_match(_SHA, x) for x in (project_sha256, event_sha256))
            or not _match(_COMMIT, commit)
            or category not in CATEGORIES
            or (correction_sha256 is None) != (evidence_sha256 is None)
            or (
                correction_sha256 is not None
                and not all(
                    _match(_SHA, x) for x in (correction_sha256, evidence_sha256)
                )
            )
        ):
            raise ValueError("invalid memory evidence")
        values = (commit, category, correction_sha256, evidence_sha256)
        with self._db() as db:
            old = db.execute(
                "SELECT commit_id,category,correction,evidence FROM errors WHERE project=? AND event=?",
                (project_sha256, event_sha256),
            ).fetchone()
            if old is not None:
                if old != values:
                    raise ValueError("contradictory event evidence")
                return "already_recorded"
            if (
                db.execute("SELECT COUNT(*) FROM errors").fetchone()[0]
                >= self.cfg.max_memory_records
            ):
                raise ValueError("memory capacity reached")
            db.execute(
                "INSERT INTO errors VALUES (?,?,?,?,?,?)",
                (project_sha256, event_sha256, *values),
            )
        return "recorded"

    def recall(self, project_sha256: str, category: str) -> dict[str, Any]:
        if not _match(_SHA, project_sha256) or category not in CATEGORIES:
            raise ValueError("invalid memory query")
        with self._db() as db:
            count = db.execute(
                "SELECT COUNT(*) FROM errors WHERE project=? AND category=?",
                (project_sha256, category),
            ).fetchone()[0]
            rows = db.execute(
                "SELECT correction,evidence FROM errors WHERE project=? AND category=? AND correction IS NOT NULL ORDER BY event LIMIT ?",
                (project_sha256, category, self.cfg.memory_query_limit),
            ).fetchall()
        return {
            "occurrences": count,
            "corrections": [
                {"correction_sha256": a, "evidence_sha256": b} for a, b in rows
            ],
            "independent_proof_verified": False,
            "automatic_reuse_authorized": False,
        }


def selection_preview(
    cfg: Config,
    selection_cfg: selector.Config,
    *,
    task: str,
    request: dict[str, Any],
    quotes: list[dict[str, Any]],
    active_model: str,
    document: Any,
    quotas: Any,
    now: int,
) -> dict[str, Any]:
    """V2.14: use V2.6 zero-price route evidence and V2.21 performance ranking."""
    if not _on(cfg, "selection"):
        return _disabled()
    if (
        not isinstance(selection_cfg, selector.Config)
        or not selection_cfg.enabled
        or task not in ("orchestrator", "developer", "auditor")
    ):
        raise ValueError("validated task selection required")
    route = routing.preview(request, quotes, now=now)
    model = route["role_models"].get(task)
    if model is None or model not in selection_cfg.models:
        raise ValueError("task incompatible with approved free route")
    # No dynamic role/transport expansion. Ranking sees only an admitted role and its quotas.
    restricted = replace(
        selection_cfg, models=(model,), require_quota=True, max_mean_cost_usd_micros=0
    )
    result = selector.preview(
        restricted, active_model=active_model, document=document, quotas=quotas, now=now
    )
    return {
        "status": result["status"],
        "recommendation": result,
        "task": task,
        "route_quote_sha256": route["quote_sha256"],
        "confirmed_free": False,
        "launch_authorized": False,
        "production_ready": False,
    }
