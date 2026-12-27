"""Offline Python import-graph analysis with optional JavaScript/TypeScript parsing."""

from __future__ import annotations

import argparse
import ast
import json
import os
import posixpath
import stat
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from opencode_pipeline.operational_limits import setting

EXCLUDED = frozenset(
    {
        "node_modules",
        "__pycache__",
        "venv",
        "dist",
        "build",
        "vendor",
        "site-packages",
        "coverage",
    }
)
JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx"})
DEFAULT_MAX_FILES = setting('v2_ext_architecture.default_max_files', 20_000)
DEFAULT_MAX_SOURCE_BYTES = setting('v2_ext_architecture.default_max_source_bytes', 1_048_576)
MAX_ENTRIES = setting('v2_ext_architecture.max_entries', 200_000)
MAX_TOTAL_SOURCE_BYTES = setting('v2_ext_architecture.max_total_source_bytes', 64 * 1024 * 1024)


def inventory(
    root: Path, max_files: int, *, max_entries: int = MAX_ENTRIES
) -> list[Path]:
    if type(max_entries) is not int or not 1 <= max_entries <= MAX_ENTRIES:
        raise ValueError("invalid entry limit")
    paths: list[Path] = []
    entries = 0

    def onerror(error: OSError) -> None:
        raise ValueError("unreadable directory") from error

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=onerror):
        entries += len(dirs) + len(files)
        if entries > max_entries:
            raise ValueError("directory inventory limit exceeded")
        parent = Path(directory)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in EXCLUDED
            and (not d.startswith(".") or d == ".opencode")
            and not (parent / d).is_symlink()
        )
        for name in sorted(files):
            p = parent / name
            if name.startswith(".") or p.suffix not in JS_SUFFIXES | {".py"}:
                continue
            if not stat.S_ISREG(p.lstat().st_mode):
                continue
            paths.append(p.relative_to(root))
            if len(paths) > max_files:
                raise ValueError("source inventory limit exceeded")
    return sorted(paths, key=lambda p: p.as_posix())


def module_name(path: Path) -> str | None:
    parts = list(path.with_suffix("").parts)
    if len(parts) > 1 and parts[0] == "src":
        parts.pop(0)
    if parts[-1] == "__init__":
        parts.pop()
    if not parts or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def read_source(path: Path, limit: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("not regular or too large")
        data = source.read(limit + 1)
        if len(data) > limit:
            raise ValueError("too large")
    return data


def strong_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Iterative Kosaraju: SCCs, not enumerations of individual cycle paths."""
    reverse: dict[str, set[str]] = {n: set() for n in graph}
    for node, targets in graph.items():
        for target in targets:
            reverse[target].add(node)
    seen: set[str] = set()
    order: list[str] = []
    for node in sorted(graph):
        if node in seen:
            continue
        stack: list[tuple[str, bool]] = [(node, False)]
        while stack:
            current, finish = stack.pop()
            if finish:
                order.append(current)
            elif current not in seen:
                seen.add(current)
                stack.append((current, True))
                stack.extend(
                    (target, False)
                    for target in sorted(graph[current], reverse=True)
                    if target not in seen
                )
    seen.clear()
    cycles: list[list[str]] = []
    for node in reversed(order):
        if node in seen:
            continue
        component: list[str] = []
        pending = [node]
        seen.add(node)
        while pending:
            current = pending.pop()
            component.append(current)
            for target in reverse[current] - seen:
                seen.add(target)
                pending.append(target)
        if len(component) > 1 or node in graph[node]:
            cycles.append(sorted(component))
    return sorted(cycles)


def analyze(
    root: Path,
    *,
    max_files: int = DEFAULT_MAX_FILES,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    typescript_module: Path | None = None,
    max_entries: int = MAX_ENTRIES,
    max_total_bytes: int = MAX_TOTAL_SOURCE_BYTES,
    timeout_seconds: int = 30,
    hotspot_limit: int = 20,
) -> dict[str, Any]:
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("root must be a real directory")
    if any(
        type(value) is not int or not 1 <= value <= high
        for value, high in (
            (max_files, DEFAULT_MAX_FILES),
            (max_source_bytes, DEFAULT_MAX_SOURCE_BYTES),
            (max_entries, MAX_ENTRIES),
            (max_total_bytes, MAX_TOTAL_SOURCE_BYTES),
            (timeout_seconds, 120),
            (hotspot_limit, DEFAULT_MAX_FILES),
        )
    ):
        raise ValueError("invalid limits")
    root = root.resolve()
    paths = inventory(root, max_files, max_entries=max_entries)
    compiler: Path | None = None
    if typescript_module is not None:
        supplied = Path(typescript_module)
        if not supplied.is_absolute():
            raise ValueError("compiler must be an explicit absolute path")
        compiler = supplied.resolve(strict=True)
        if not compiler.is_file() or compiler.is_relative_to(root):
            raise ValueError("trusted compiler must be a file outside the repository")
    modules: dict[str, list[str]] = defaultdict(list)
    graph: dict[str, set[str]] = {}
    counts = dict(
        python_files=0,
        python_parsed=0,
        python_parse_errors=0,
        python_skipped=0,
        js_ts_inventory_only=0,
        ambiguous_imports=0,
        external_or_unresolved_absolute=0,
        unresolved_relative=0,
        dynamic_import_sites=0,
        static_import_references=0,
        js_ts_parsed=0,
        js_ts_parse_errors=0,
        js_ts_skipped=0,
        js_ts_unresolved_relative=0,
        js_ts_external_or_unresolved=0,
        js_ts_ambiguous=0,
        js_ts_dynamic_sites=0,
    )
    files: list[dict[str, Any]] = []
    total_bytes = 0
    js_inputs: list[dict[str, str]] = []
    for p in paths:
        if p.suffix == ".py":
            name = module_name(p)
            key = p.as_posix()
            graph[key] = set()
            if name is not None:
                modules[name].append(key)

    def resolve(source: str, names: list[str], relative: bool) -> None:
        counts["static_import_references"] += 1
        for name in names:
            candidates = modules.get(name, [])
            if len(candidates) > 1:
                counts["ambiguous_imports"] += 1
                return
            if candidates:
                graph[source].add(candidates[0])
                return
        counts[
            "unresolved_relative" if relative else "external_or_unresolved_absolute"
        ] += 1

    for p in paths:
        key = p.as_posix()
        row: dict[str, Any] = {
            "path": key,
            "status": "inventory_only",
            "language": "python" if p.suffix == ".py" else "javascript_typescript",
            "fan_in": None,
            "fan_out": None,
        }
        files.append(row)
        if p.suffix != ".py":
            if compiler is None:
                counts["js_ts_inventory_only"] += 1
                continue
            graph[key] = set()
            try:
                data = read_source(
                    root / p, min(max_source_bytes, max_total_bytes - total_bytes)
                )
                total_bytes += len(data)
                js_inputs.append({"path": key, "source": data.decode("utf-8-sig")})
            except (OSError, ValueError):
                row["status"] = "skipped"
                counts["js_ts_skipped"] += 1
            continue
        counts["python_files"] += 1
        try:
            source = read_source(
                root / p, min(max_source_bytes, max_total_bytes - total_bytes)
            )
        except (OSError, ValueError):
            row["status"] = "skipped"
            counts["python_skipped"] += 1
            continue
        total_bytes += len(source)
        try:
            tree = ast.parse(source, filename=key)
        except (SyntaxError, ValueError, RecursionError):
            row["status"] = "parse_error"
            counts["python_parse_errors"] += 1
            continue
        row["status"] = "parsed"
        counts["python_parsed"] += 1
        name = module_name(p)
        package = (
            (name if p.name == "__init__.py" else name.rpartition(".")[0])
            if name
            else ""
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolve(key, [alias.name], False)
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = package.split(".") if package else []
                    if node.level > len(parts):
                        for _ in node.names:
                            resolve(key, [], True)
                        continue
                    prefix = ".".join(parts[: len(parts) - node.level + 1])
                    base = ".".join(x for x in (prefix, base) if x)
                for alias in node.names:
                    targets = [f"{base}.{alias.name}"] if alias.name != "*" else []
                    if base:
                        targets.append(base)
                    resolve(key, targets, bool(node.level))
            elif isinstance(node, ast.Call):
                func = node.func
                if (
                    isinstance(func, ast.Name)
                    and func.id in {"__import__", "import_module"}
                ) or (isinstance(func, ast.Attribute) and func.attr == "import_module"):
                    counts["dynamic_import_sites"] += 1
    if compiler is not None and js_inputs:
        helper = Path(__file__).with_name("v2_ext_architecture_js.cjs")
        try:
            proc = subprocess.run(
                ["node", str(helper), str(compiler)],
                input=json.dumps(js_inputs, ensure_ascii=True),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=True,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k in {"PATH", "SYSTEMROOT", "WINDIR"}
                },
            )
            results = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ValueError("optional JS/TS parser failed") from exc
        rows_by_path = {row["path"]: row for row in files}
        js_paths = {p.as_posix() for p in paths if p.suffix in JS_SUFFIXES}
        for result in results:
            key = result["path"]
            row = rows_by_path[key]
            row["status"] = result["status"]
            if row["status"] == "parse_error":
                counts["js_ts_parse_errors"] += 1
                continue
            counts["js_ts_parsed"] += 1
            counts["js_ts_dynamic_sites"] += result["dynamic"]
            for ref in result["refs"]:
                if not ref.startswith(("./", "../")):
                    counts["js_ts_external_or_unresolved"] += 1
                    continue
                base = posixpath.normpath(posixpath.join(posixpath.dirname(key), ref))
                if base in js_paths:
                    graph[key].add(base)
                    continue
                candidates = {
                    candidate
                    for suffix in JS_SUFFIXES
                    for candidate in (base + suffix, base + "/index" + suffix)
                    if candidate in js_paths
                }
                if len(candidates) == 1:
                    graph[key].update(candidates)
                elif candidates:
                    counts["js_ts_ambiguous"] += 1
                else:
                    counts["js_ts_unresolved_relative"] += 1
    incoming = dict.fromkeys(graph, 0)
    for connected in graph.values():
        for target in connected:
            incoming[target] += 1
    for row in files:
        key = row["path"]
        if key in graph:
            row["fan_in"] = incoming[key]
            row["fan_out"] = len(graph[key]) if row["status"] == "parsed" else None
    edges = [
        {"from": node, "to": target}
        for node in sorted(graph)
        for target in sorted(graph[node])
    ]
    cycles = strong_cycles(graph)
    counts["edges"] = len(edges)
    counts["cyclic_components"] = len(cycles)
    counts["duplicate_module_names"] = sum(len(v) > 1 for v in modules.values())
    parsed_all = not (counts["python_parse_errors"] or counts["python_skipped"])
    return {
        "schema": "v3-architecture/1",
        "analysis_kind": "static_source_imports",
        "python_parse_complete": parsed_all,
        "python_analysis_complete": parsed_all
        and not any(
            counts[k]
            for k in (
                "ambiguous_imports",
                "unresolved_relative",
                "external_or_unresolved_absolute",
                "dynamic_import_sites",
            )
        ),
        "javascript_typescript_parser_enabled": compiler is not None,
        "repository_analysis_complete": False,
        "runtime_verified": False,
        "counts": counts,
        "files": files,
        "edges": edges,
        "cycles": cycles,
        "hotspots": [
            {"path": p, "fan_in": incoming[p]}
            for p in sorted(graph, key=lambda p: (-incoming[p], p))[:hotspot_limit]
        ],
        "limitations": [
            "Python AST; JS/TS inventory unless trusted parser supplied",
            "JS/TS syntax only; relative exact/extension/index heuristic; no tsconfig, aliases or package resolution",
            "JS/TS type imports included; shadowed require may be counted",
            "No runtime or dynamic import resolution",
            "Root/src module-name heuristic; no sys.path or package execution",
            "Conditional imports included; implicit parent-package imports omitted",
            "Unresolved absolute imports may be external or internal",
            "Relative and ambiguous imports may be unresolved",
            "No dependency vulnerability or production qualification",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--typescript-module", type=Path)
    for name, default in (
        ("max_files", DEFAULT_MAX_FILES),
        ("max_source_bytes", DEFAULT_MAX_SOURCE_BYTES),
        ("max_entries", MAX_ENTRIES),
        ("max_total_bytes", MAX_TOTAL_SOURCE_BYTES),
        ("timeout_seconds", 30),
        ("hotspot_limit", 20),
    ):
        parser.add_argument("--" + name.replace("_", "-"), type=int, default=default)
    args = parser.parse_args(argv)
    try:
        report = analyze(
            args.root,
            typescript_module=args.typescript_module,
            max_files=args.max_files,
            max_source_bytes=args.max_source_bytes,
            max_entries=args.max_entries,
            max_total_bytes=args.max_total_bytes,
            timeout_seconds=args.timeout_seconds,
            hotspot_limit=args.hotspot_limit,
        )
        payload = (
            json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
        ).encode()
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
    except (OSError, ValueError, RecursionError):
        parser.exit(2, "architecture analysis failed; discard any incomplete output\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
