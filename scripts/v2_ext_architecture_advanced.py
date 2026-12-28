"""Opt-in static enrichment of the V2.17 graph; never execute repository sources."""

from __future__ import annotations

import argparse
import ast
import json
import os
import posixpath
import subprocess
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath
from typing import Any

from scripts import v2_ext_architecture as base


def _inside(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or "\\" in value
        or "\x00" in value
        or ":" in value
        or value.startswith("/")
    ):
        raise ValueError("invalid relative path")
    result = posixpath.normpath(value)
    if result == ".." or result.startswith("../"):
        raise ValueError("path outside root")
    return result


def _aliases(value: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    if not isinstance(value, Mapping) or len(value) > 1000:
        raise ValueError("invalid aliases")
    out = {}
    for key, targets in value.items():
        if (
            not isinstance(key, str)
            or not key
            or len(key) > 4096
            or key.startswith((".", "/"))
            or any(c in key for c in ("\\", "\x00", ":"))
            or key.count("*") > 1
        ):
            raise ValueError("invalid alias pattern")
        if not isinstance(targets, (list, tuple)) or not 1 <= len(targets) <= 32:
            raise ValueError("invalid alias targets")
        for target in targets:
            if (
                not isinstance(target, str)
                or target.count("*") > key.count("*")
                or not target
                or len(target) > 4096
                or any(c in target for c in ("\\", "\x00", ":"))
                or target.startswith("/")
            ):
                raise ValueError("invalid alias target")
        out[key] = tuple(targets)
    return out


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    python_dynamic: bool = True
    js_dynamic: bool = True
    resolve_aliases: bool = True
    concat: bool = True
    extension_substitution: bool = False
    typescript_module: str | None = None
    tsconfig: str | None = None
    aliases: Mapping[str, Any] | None = None
    base_dir: str = "."
    max_files: int = 20_000
    max_source_bytes: int = 1_048_576
    max_total_bytes: int = 64 * 1024 * 1024
    max_refs: int = 100_000
    timeout_seconds: int = 30

    def __post_init__(self) -> None:
        for key in (
            "enabled",
            "python_dynamic",
            "js_dynamic",
            "resolve_aliases",
            "concat",
            "extension_substitution",
        ):
            if type(getattr(self, key)) is not bool:
                raise ValueError("invalid boolean")
        for key, high in (
            ("max_files", base.DEFAULT_MAX_FILES),
            ("max_source_bytes", base.DEFAULT_MAX_SOURCE_BYTES),
            ("max_total_bytes", base.MAX_TOTAL_SOURCE_BYTES),
            ("max_refs", 200_000),
            ("timeout_seconds", 120),
        ):
            val = getattr(self, key)
            if type(val) is not int or not 1 <= val <= high:
                raise ValueError("invalid limit")
        if self.typescript_module is not None and (
            not isinstance(self.typescript_module, str)
            or not Path(self.typescript_module).is_absolute()
        ):
            raise ValueError("compiler must be absolute")
        _inside(self.base_dir)
        if self.tsconfig is not None:
            _inside(self.tsconfig)
            if self.aliases is not None or self.base_dir != ".":
                raise ValueError("choose explicit aliases or tsconfig")
        if self.aliases is not None:
            object.__setattr__(self, "aliases", _aliases(self.aliases))
            for targets in self.aliases.values():
                for target in targets:
                    _inside(posixpath.join(self.base_dir, target))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Config:
        if not isinstance(data, Mapping) or set(data) - {f.name for f in fields(cls)}:
            raise ValueError("unknown configuration field")
        return cls(**data)


def _config_text(root: Path, name: str, limit: int) -> str:
    p = root
    for part in PurePosixPath(_inside(name)).parts:
        p = p / part
        if p.is_symlink():
            raise ValueError("symlink configuration refused")
    return base.read_source(p, limit).decode("utf-8-sig")


def _python_refs(tree: ast.AST) -> list[tuple[int, str | None]]:
    # Heuristic: imported bindings may be shadowed; no runtime inference.
    modules = {"importlib"}
    functions = {"__import__"}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            modules.update(a.asname or a.name for a in n.names if a.name == "importlib")
        elif isinstance(n, ast.ImportFrom) and n.module == "importlib" and not n.level:
            functions.update(
                a.asname or a.name for a in n.names if a.name == "import_module"
            )

    def string(n: ast.AST | None) -> str | None:
        return (
            n.value
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and len(n.value) <= 4096
            else None
        )

    refs = []
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        builtin = isinstance(f, ast.Name) and f.id == "__import__"
        match = (isinstance(f, ast.Name) and f.id in functions) or (
            isinstance(f, ast.Attribute)
            and f.attr == "import_module"
            and isinstance(f.value, ast.Name)
            and f.value.id in modules
        )
        if not match:
            continue
        ref = string(n.args[0]) if n.args and not n.keywords else None
        if builtin and len(n.args) != 1:
            ref = None
        if ref and ref.startswith("."):
            pkg = string(n.args[1]) if not builtin and len(n.args) == 2 else None
            level = len(ref) - len(ref.lstrip("."))
            parts = pkg.split(".") if pkg else []
            ref = (
                ".".join(
                    parts[: len(parts) - level + 1]
                    + ([ref[level:]] if ref[level:] else [])
                )
                if level <= len(parts) and all(p.isidentifier() for p in parts)
                else None
            )
        refs.append((n.lineno, ref))
    return refs


def _alias_targets(
    ref: str, aliases: Mapping[str, tuple[str, ...]]
) -> list[str] | None:
    if ref in aliases and "*" not in ref:
        return list(aliases[ref])
    matches = []
    for pat, targets in aliases.items():
        if "*" not in pat:
            continue
        pre, post = pat.split("*")
        if (
            ref.startswith(pre)
            and ref.endswith(post)
            and len(ref) >= len(pre) + len(post)
        ):
            capture = ref[len(pre) : len(ref) - len(post) if post else len(ref)]
            matches.append((len(pre), pat, capture, targets))
    if not matches:
        return None
    matches.sort(key=lambda m: (-m[0], m[1]))
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return []
    _, _, capture, targets = matches[0]
    return [t.replace("*", capture) for t in targets]


def _js_candidates(path: str, paths: set[str], substitute: bool) -> set[str]:
    if path in paths:
        return {path}
    if substitute:
        suffix = PurePosixPath(path).suffix
        replacements = {
            ".js": (".ts", ".tsx"),
            ".jsx": (".tsx",),
            ".mjs": (".mts",),
            ".cjs": (".cts",),
        }
        candidates = {
            path[: -len(suffix)] + s
            for s in replacements.get(suffix, ())
            if path[: -len(suffix)] + s in paths
        }
        if candidates:
            return candidates
    return {
        p
        for s in base.JS_SUFFIXES
        for p in (path + s, path + "/index" + s)
        if p in paths
    }


def analyze(root: Path, config: Config) -> dict[str, Any]:
    if not config.enabled:
        return {
            "schema": "v3-architecture-advanced/1",
            "status": "disabled",
            "runtime_verified": False,
            "repository_analysis_complete": False,
        }
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("invalid root")
    root = root.resolve()
    compiler = (
        Path(config.typescript_module).resolve(strict=True)
        if config.typescript_module
        else None
    )
    if compiler and (not compiler.is_file() or compiler.is_relative_to(root)):
        raise ValueError("compiler must be outside repository")
    if config.tsconfig and compiler is None:
        raise ValueError("tsconfig requires trusted compiler")
    cfgtext = (
        _config_text(root, config.tsconfig, config.max_source_bytes)
        if config.tsconfig
        else None
    )
    paths = base.inventory(root, config.max_files)
    total = 0
    js = []
    py = []
    errors = []
    skipped = []
    modules = defaultdict(list)
    js_paths = {p.as_posix() for p in paths if p.suffix in base.JS_SUFFIXES}
    for p in paths:
        name = base.module_name(p) if p.suffix == ".py" else None
        if name:
            modules[name].append(p.as_posix())
        try:
            source = base.read_source(
                root / p, min(config.max_source_bytes, config.max_total_bytes - total)
            )
            total += len(source)
        except (OSError, ValueError):
            skipped.append(p.as_posix())
            continue
        if p.suffix == ".py" and config.python_dynamic:
            try:
                tree = ast.parse(source, filename=p.as_posix())
            except (SyntaxError, ValueError, RecursionError):
                errors.append(p.as_posix())
                continue
            py.append((p.as_posix(), _python_refs(tree)))
        elif p.suffix in base.JS_SUFFIXES and compiler:
            try:
                js.append({"path": p.as_posix(), "source": source.decode("utf-8-sig")})
            except UnicodeError:
                skipped.append(p.as_posix())
    # Preserve original graph semantics; the additional budget is enforced before invoking V2.17.
    if skipped:
        raise ValueError("source unreadable or configured budget exceeded")
    baseline = base.analyze(
        root,
        max_files=config.max_files,
        max_source_bytes=config.max_source_bytes,
        typescript_module=compiler,
        max_total_bytes=config.max_total_bytes,
        timeout_seconds=config.timeout_seconds,
    )
    graph: dict[str, set[str]] = {
        f["path"]: set()
        for f in baseline["files"]
        if f["language"] == "python" or compiler
    }
    for edge in baseline["edges"]:
        graph[edge["from"]].add(edge["to"])
    counts = Counter(
        {
            k: 0
            for k in (
                "resolved",
                "unresolved",
                "nonliteral",
                "ambiguous",
                "outside_root",
            )
        }
    )
    evidence: list[dict[str, Any]] = []

    def record(
        src: str, line: int, kind: str, status: str, target: str | None = None
    ) -> None:
        if len(evidence) >= config.max_refs:
            raise ValueError("reference limit")
        counts[status] += 1
        row = {"from": src, "line": line, "kind": kind, "status": status}
        if target is not None:
            graph[src].add(target)
            row["to"] = target
        evidence.append(row)

    for src, refs in py:
        for line, ref in refs:
            candidates = modules.get(ref, []) if ref else []
            status = (
                "nonliteral"
                if ref is None
                else "ambiguous"
                if len(candidates) > 1
                else "resolved"
                if candidates
                else "unresolved"
            )
            record(
                src,
                line,
                "python_dynamic",
                status,
                candidates[0] if status == "resolved" else None,
            )
    aliases = config.aliases or {}
    base_dir = config.base_dir
    if compiler:
        helper = Path(__file__).with_name("v2_ext_architecture_advanced.cjs")
        try:
            proc = subprocess.run(
                ["node", str(helper), str(compiler)],
                input=json.dumps(
                    {
                        "config": cfgtext,
                        "inputs": js,
                        "concat": config.concat,
                        "max_refs": config.max_refs,
                    }
                ),
                capture_output=True,
                text=True,
                check=True,
                timeout=config.timeout_seconds,
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k in {"PATH", "SYSTEMROOT", "WINDIR"}
                },
            )
            result = json.loads(proc.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ValueError("advanced JS/TS parser failed") from exc
        if cfgtext is not None:
            opts = result["options"]
            config_dir = posixpath.dirname(config.tsconfig or "")
            if (
                not isinstance(opts["base_dir"], str)
                or opts["base_dir"].startswith("/")
                or "\\" in opts["base_dir"]
                or ":" in opts["base_dir"]
            ):
                raise ValueError("invalid baseUrl")
            base_dir = _inside(posixpath.join(config_dir, opts["base_dir"]))
            aliases = _aliases(opts["aliases"])
            for alias_targets in aliases.values():
                for t in alias_targets:
                    _inside(posixpath.join(base_dir, t))
        for file in result["results"]:
            src = file["path"]
            if file["status"] == "parse_error":
                errors.append(src)
                continue
            for entry in file["refs"]:
                kind, ref, line = entry["kind"], entry["ref"], entry["line"]
                dynamic = kind in {"dynamic", "require"}
                if dynamic and not config.js_dynamic:
                    continue
                if ref is None:
                    if dynamic:
                        record(src, line, kind, "nonliteral")
                    continue
                if ref.startswith(("./", "../")):
                    if (
                        not dynamic
                        and kind != "type"
                        and not config.extension_substitution
                    ):
                        continue
                    targets = [posixpath.join(posixpath.dirname(src), ref)]
                elif config.resolve_aliases:
                    matched = _alias_targets(ref, aliases)
                    if matched is None:
                        if dynamic:
                            record(src, line, kind, "unresolved")
                        continue
                    if not matched:
                        record(src, line, kind, "ambiguous")
                        continue
                    targets = [posixpath.join(base_dir, t) for t in matched]
                else:
                    continue
                status = "unresolved"
                target = None
                for candidate in targets:
                    try:
                        path = _inside(candidate)
                    except ValueError:
                        status = "outside_root"
                        break
                    js_candidates = _js_candidates(
                        path, js_paths, config.extension_substitution
                    )
                    if len(js_candidates) > 1:
                        status = "ambiguous"
                        break
                    if js_candidates:
                        status = "resolved"
                        target = next(iter(js_candidates))
                        break
                record(src, line, kind, status, target)
    return {
        "schema": "v3-architecture-advanced/1",
        "status": "analyzed",
        "runtime_verified": False,
        "repository_analysis_complete": False,
        "js_status": "parsed" if compiler else "compiler_not_configured",
        "counts": dict(counts),
        "parse_errors": sorted(set(errors)),
        "evidence": sorted(
            evidence, key=lambda x: (x["from"], x["line"], x["kind"], x.get("to", ""))
        ),
        "edges": [
            {"from": src, "to": dst}
            for src in sorted(graph)
            for dst in sorted(graph[src])
        ],
        "cycles": base.strong_cycles(graph),
        "baseline_counts": baseline["counts"],
        "limitations": [
            "Potential static edges only; bindings may be shadowed",
            "No execution or runtime resolution",
            "Single tsconfig; extends/references refused; no package exports or node_modules resolution",
            "Alias resolution uses conservative exact/extension/index heuristic; no baseUrl-only lookup",
            "V2.17 original graph remains in report; flags control enrichment only",
            "No production qualification",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        config = Config.from_mapping(
            json.loads(base.read_source(args.config, 1_048_576))
        )
        report = analyze(args.root, config)
        with os.fdopen(
            os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            json.dump(report, f, indent=2, sort_keys=True)
            f.write("\n")
    except (OSError, ValueError, RecursionError):
        parser.exit(
            2, "advanced architecture analysis failed; discard incomplete output\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
