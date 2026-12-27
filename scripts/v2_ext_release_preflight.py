"""Local preflight of the isolated V2.15–V2.19 candidate, not release approval."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

FILES = tuple(
    sorted(
        (
            "V2.15-tests.txt",
            "V2_15_TELEGRAM.md",
            "V2_16_PERFORMANCE.md",
            "V2_17_ARCHITECTURE.md",
            "V2_18_DEPENDENCIES.md",
            "V2_19_PREFLIGHT.md",
            "scripts/v2_ext_telegram.py",
            "scripts/v2_ext_performance.py",
            "scripts/v2_ext_architecture.py",
            "scripts/v2_ext_architecture_js.cjs",
            "scripts/v2_ext_dependencies.py",
            "scripts/v2_ext_release_preflight.py",
            "tests/test_v2_ext_telegram.py",
            "tests/test_v2_ext_performance.py",
            "tests/test_v2_ext_architecture.py",
            "tests/test_v2_ext_dependencies.py",
            "tests/test_v2_ext_release_preflight.py",
        )
    )
)
EXPECTED_TESTS = 80  # exact inventory: 70 existing + 10 preflight tests
MAX_FILE = 2 * 1024 * 1024
REQUIREMENTS = (
    "v2_reference_and_v1_v2_preservation",
    "v2_14_full_source",
    "full_patch_clean_application",
    "full_repository_regression",
    "ruff",
    "mypy",
    "python_3_12",
    "docker_native_ecc",
    "github_actions",
    "real_telegram_and_provider_paths",
    "trusted_current_vulnerability_evidence",
    "independent_claude_review",
    "operator_release_decision",
)


def inventory(root: Path) -> dict[str, Any]:
    root = root.absolute()
    if root.resolve() != root or not root.is_dir():
        raise ValueError("candidate-root")
    found = []
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("candidate-symlink")
        if path.is_dir():
            if path.relative_to(root).as_posix() not in ("scripts", "tests"):
                raise ValueError("candidate-extra-directory")
            continue
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("candidate-special-file")
        found.append(path.relative_to(root).as_posix())
    if tuple(sorted(found)) != FILES:
        raise ValueError("candidate-file-set")
    rows = []
    for name in FILES:
        with (root / name).open("rb") as stream:
            content = stream.read(MAX_FILE + 1)
        if len(content) > MAX_FILE:
            raise ValueError("candidate-file-size")
        rows.append(
            {
                "path": name,
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        )
    raw = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
    return {"files": rows, "sha256": hashlib.sha256(raw).hexdigest()}


def parse_summary(log: str) -> tuple[int, int, int] | None:
    counts = re.findall(r"^Ran ([0-9]+) tests? in [0-9.]+s$", log, re.M)
    matches = list(re.finditer(r"^(OK|FAILED)(?: \(([^\n]*)\))?$", log, re.M))
    if len(counts) != 1 or len(matches) != 1 or log[matches[0].end() :].strip():
        return None
    status, values = matches[0].groups()
    fields: dict[str, int] = {}
    for part in values.split(", ") if values else []:
        m = re.fullmatch(
            r"(skipped|failures|errors|expected failures|unexpected successes)=([0-9]+)",
            part,
        )
        if not m or m[1] in fields:
            return None
        fields[m[1]] = int(m[2])
    failures = sum(v for k, v in fields.items() if k != "skipped")
    if status == "FAILED" and not failures:
        failures = 1
    return int(counts[0]), fields.get("skipped", 0), failures


def test_pass(ran: int, skipped: int, failures: int, code: int) -> bool:
    return (ran, skipped, failures, code) == (EXPECTED_TESTS, 0, 0, 0)


def report(
    before: dict[str, Any],
    after: dict[str, Any],
    python_ok: bool,
    js_ok: bool,
    summary: tuple[int, int, int] | None,
    code: int,
) -> dict[str, Any]:
    unchanged = before == after
    passed = summary is not None and test_pass(*summary, code)
    return {
        "schema": "v3-isolated-preflight/1",
        "scope": "V2.15–V2.19 isolated sources only",
        "manifest": before,
        "source_unchanged": unchanged,
        "python_syntax_passed": python_ok,
        "javascript_syntax_passed": js_ok,
        "unit_tests": {
            "expected": EXPECTED_TESTS,
            "ran": summary[0] if summary else None,
            "skipped": summary[1] if summary else None,
            "failures_or_other_nonpass": summary[2] if summary else None,
            "exit_code": code,
            "passed": passed,
        },
        "local_preflight_passed": unchanged and python_ok and js_ok and passed,
        "unverified_release_requirements": list(REQUIREMENTS),
        "release_status": "BLOCKED",
        "production_ready": False,
        "publication_authorized": False,
    }


def run(root: Path, compiler: Path | None) -> dict[str, Any]:
    """Run only against trusted, freshly extracted sources. Not a sandbox."""
    root = root.absolute()
    before = inventory(root)
    python_ok = True
    try:
        for name in FILES:
            if name.endswith(".py"):
                compile((root / name).read_bytes(), name, "exec")
    except (SyntaxError, ValueError):
        python_ok = False
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if compiler is not None:
        compiler = compiler.resolve(strict=True)
        if not compiler.is_file() or compiler.is_relative_to(root):
            raise ValueError("external trusted TypeScript compiler required")
        env["V2_TEST_TYPESCRIPT"] = str(compiler)
    js_ok = False
    node = shutil.which("node", path=env.get("PATH"))
    if node:
        try:
            js_ok = (
                subprocess.run(
                    [node, "--check", "scripts/v2_ext_architecture_js.cjs"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    timeout=30,
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    summary = None
    code = 2
    if python_ok:
        try:
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "unittest",
                    "discover",
                    "-s",
                    "tests",
                    "-p",
                    "test_v2_ext_*.py",
                    "-v",
                ],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=180,
            )
            summary = parse_summary(proc.stderr)
            code = proc.returncode
        except (OSError, subprocess.TimeoutExpired):
            pass
    after = inventory(root)
    result = report(before, after, python_ok, js_ok, summary, code)
    result["environment"] = {
        "python": sys.version.split()[0],
        "tool_presence_only": {
            name: bool(shutil.which(name))
            for name in ("ruff", "mypy", "docker", "python3.12")
        },
        "typescript_compiler_configured": compiler is not None,
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path)
    parser.add_argument(
        "--run-local-tests",
        action="store_true",
        required=True,
        help="explicitly execute tests in trusted isolated sources",
    )
    parser.add_argument("--typescript-module", type=Path)
    args = parser.parse_args()
    try:
        result = run(args.candidate, args.typescript_module)
    except (OSError, ValueError):
        parser.exit(
            2,
            "Preflight refused: invalid or modified candidate / tool configuration.\n",
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    # 3 = local pass but release blocked; never a production-success exit.
    return 3 if result["local_preflight_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
