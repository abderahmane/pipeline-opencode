"""Opt-in isolated qualification V2.15–V2.29. Never admits production."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from scripts.v2_ext_release_preflight import REQUIREMENTS, parse_summary


@dataclass(frozen=True)
class Config:
    enabled: bool = False
    test_timeout_seconds: int = 180
    syntax_timeout_seconds: int = 30
    max_file_bytes: int = 2 * 1024 * 1024
    typescript_module: str | None = None

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("enabled")
        for name in (
            "test_timeout_seconds",
            "syntax_timeout_seconds",
            "max_file_bytes",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(name)
        if self.typescript_module is not None and (
            not isinstance(self.typescript_module, str) or not self.typescript_module
        ):
            raise ValueError("typescript_module")


def inventory(root: Path, expected: dict[str, str], limit: int) -> dict[str, str]:
    root = root.absolute()
    if (
        root.resolve() != root
        or not root.is_dir()
        or not isinstance(expected, dict)
        or not expected
    ):
        raise ValueError("invalid root or inventory")
    for name, digest in expected.items():
        if not isinstance(name, str) or not isinstance(digest, str):
            raise ValueError("invalid manifest")
        p = PurePosixPath(name)
        if (
            p.is_absolute()
            or ".." in p.parts
            or p.as_posix() != name
            or name == "."
            or "\\" in name
            or not re.fullmatch("[0-9a-f]{64}", digest)
        ):
            raise ValueError("invalid manifest entry")
    dirs = {
        p.as_posix()
        for name in expected
        for p in PurePosixPath(name).parents
        if p.as_posix() != "."
    }
    found = {}
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError("symlink")
        if path.is_dir():
            if name not in dirs:
                raise ValueError("unexpected directory")
            continue
        if name not in expected or not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("unexpected file")
        with path.open("rb") as f:
            raw = f.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("file limit")
        found[name] = hashlib.sha256(raw).hexdigest()
    if found != expected:
        raise ValueError("inventory mismatch")
    return dict(sorted(found.items()))


def validate_groups(files: dict[str, str], groups: list[dict[str, Any]]) -> None:
    if not isinstance(groups, list) or not groups:
        raise ValueError("missing groups")
    names = []
    for group in groups:
        if not isinstance(group, dict) or set(group) != {"modules", "expected"}:
            raise ValueError("invalid test group")
        if (
            type(group["expected"]) is not int
            or group["expected"] <= 0
            or not isinstance(group["modules"], list)
            or not group["modules"]
        ):
            raise ValueError("invalid count or modules")
        for module in group["modules"]:
            if not isinstance(module, str) or not re.fullmatch(
                r"test_[a-zA-Z0-9_]+", module
            ):
                raise ValueError("invalid test module")
            names.append("tests/" + module + ".py")
    expected = {f for f in files if re.fullmatch(r"tests/test_[a-zA-Z0-9_]+\.py", f)}
    if len(names) != len(set(names)) or set(names) != expected:
        raise ValueError("test group coverage mismatch")


def group_pass(code: int, summary: tuple[int, int, int] | None, expected: int) -> bool:
    return code == 0 and summary == (expected, 0, 0)


def configuration_audit(root: Path) -> dict[str, Any]:
    """Inventory schemas, not proof all business settings are configurable."""
    legacy = {
        "V2.15": (
            "v2_ext_telegram",
            "délais et polling configurables; activation CLI explicite; intégration réelle non vérifiée",
        ),
        "V2.16": (
            "v2_ext_performance",
            "période, seuil, modèles et budgets configurables; routage réel non modifié",
        ),
        "V2.17": (
            "v2_ext_architecture",
            "budgets, délai et hotspots configurables en API/CLI; exclusions internes fixes",
        ),
        "V2.18": (
            "v2_ext_dependencies",
            "budgets de scan et snapshot configurables en API/CLI; connecteur LIVE à harmoniser",
        ),
        "V2.19": (
            "v2_ext_release_preflight",
            "inventaire de livraison figé; remplacé en usage isolé par V2.29",
        ),
    }
    rows: dict[str, Any] = {
        "V2.0–V2.14": {
            "status": "unverified",
            "reason": "full source and integration unavailable",
        }
    }
    for lot, (module, note) in legacy.items():
        rows[lot] = {"status": "partial", "module": module, "finding": note}
    modules = (
        "measurement",
        "selection",
        "telegram_control",
        "dashboard_auto",
        "dependencies_live",
        "architecture_advanced",
        "provider_health",
        "independent_audit",
        "backup",
        "qualification_final",
    )
    for number, module in enumerate(modules, 20):
        path = root / "scripts" / ("v2_ext_" + module + ".py")
        tree = ast.parse(path.read_bytes())
        classes = [
            c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "Config"
        ]
        fields = [
            n.target.id
            for c in classes
            for n in c.body
            if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
        ]
        default_disabled = any(
            isinstance(n, ast.AnnAssign)
            and isinstance(n.target, ast.Name)
            and n.target.id == "enabled"
            and isinstance(n.value, ast.Constant)
            and n.value.value is False
            for c in classes
            for n in c.body
        )
        rows[f"V2.{number}"] = {
            "status": "explicit_schema_detected"
            if default_disabled
            else "needs_review",
            "module": path.name,
            "fields": fields,
            "default_disabled": default_disabled,
            "complete_business_parameterization_proven": False,
        }
    return rows


def result(
    unchanged: bool,
    python_ok: bool,
    js_ok: bool,
    groups: list[dict[str, Any]],
    audit: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema": "v3.29-isolated-qualification/1",
        "status": "completed",
        "scope": "V2.15–V2.29 isolated candidate",
        "source_unchanged": unchanged,
        "python_syntax_passed": python_ok,
        "javascript_syntax_passed": js_ok,
        "test_groups": groups,
        "local_preflight_passed": bool(groups)
        and unchanged
        and python_ok
        and js_ok
        and all(g.get("passed") is True for g in groups),
        "configuration_audit": audit,
        "release_status": "BLOCKED",
        "production_ready": False,
        "publication_authorized": False,
        "unverified_release_requirements": [
            *REQUIREMENTS,
            "complete_configurability",
            "real_runner_integration",
        ],
    }


def run(root: Path, manifest: dict[str, Any], cfg: Config) -> dict[str, Any]:
    if not cfg.enabled:
        return {
            "status": "disabled",
            "production_ready": False,
            "publication_authorized": False,
        }
    root = root.absolute()
    if not isinstance(manifest, dict) or set(manifest) != {"files", "groups"}:
        raise ValueError("invalid manifest envelope")
    before = inventory(root, manifest["files"], cfg.max_file_bytes)
    validate_groups(before, manifest["groups"])
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if cfg.typescript_module:
        compiler = Path(cfg.typescript_module).resolve(strict=True)
        if compiler.is_relative_to(root) or not compiler.is_file():
            raise ValueError("external trusted compiler required")
        env["V2_TEST_TYPESCRIPT"] = str(compiler)
    python_ok = True
    try:
        for name in before:
            if name.endswith(".py"):
                compile((root / name).read_bytes(), name, "exec")
    except (SyntaxError, ValueError):
        python_ok = False
    node = shutil.which("node", path=env.get("PATH"))
    js_ok = bool(node)
    for name in before:
        if name.endswith((".js", ".cjs", ".mjs")) and node:
            try:
                js_ok &= (
                    subprocess.run(
                        [node, "--check", name],
                        cwd=root,
                        env=env,
                        capture_output=True,
                        timeout=cfg.syntax_timeout_seconds,
                    ).returncode
                    == 0
                )
            except (OSError, subprocess.TimeoutExpired):
                js_ok = False
    groups = []
    for group in manifest["groups"]:
        summary = None
        code = 2
        failure = None
        if python_ok:
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "unittest",
                        "-v",
                        *["tests/" + m + ".py" for m in group["modules"]],
                    ],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=cfg.test_timeout_seconds,
                )
                summary = parse_summary(proc.stderr)
                code = proc.returncode
                log = proc.stderr + proc.stdout
            except (OSError, subprocess.TimeoutExpired) as exc:
                failure = type(exc).__name__
                log = ""
        else:
            log = ""
        groups.append(
            {
                "modules": group["modules"],
                "expected": group["expected"],
                "summary": summary,
                "exit_code": code,
                "passed": group_pass(code, summary, group["expected"]),
                "failure": failure,
                "log": log,
            }
        )
    after = inventory(root, manifest["files"], cfg.max_file_bytes)
    r = result(before == after, python_ok, js_ok, groups, configuration_audit(root))
    r["environment"] = {
        "python": sys.version.split()[0],
        "typescript_configured": bool(cfg.typescript_module),
        "tool_presence_only": {
            name: bool(shutil.which(name))
            for name in ("ruff", "mypy", "docker", "python3.12")
        },
    }
    return r


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--manifest", required=True, type=Path)
    p.add_argument("--config", required=True, type=Path)
    a = p.parse_args()
    try:
        cfg = Config(**json.loads(a.config.read_text()))
        r = run(a.root, json.loads(a.manifest.read_text()), cfg)
    except (OSError, ValueError, TypeError) as exc:
        p.exit(2, "Qualification refused: " + type(exc).__name__ + "\n")
    print(json.dumps(r, indent=2, ensure_ascii=False))
    return 3 if r.get("local_preflight_passed") else 2


if __name__ == "__main__":
    raise SystemExit(main())
