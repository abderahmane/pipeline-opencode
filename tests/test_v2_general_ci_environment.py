"""The general CI must exercise the real Make and isolated Git contracts."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
TEST_JOB = CI.split("\n  test:\n", 1)[1].split("\n  smoke:\n", 1)[0]


class GeneralCIEnvironmentTests(unittest.TestCase):
    def test_tools_installed_before_checkout(self):
        install = TEST_JOB.index("apt-get install -y -qq git make")
        checkout = TEST_JOB.index("uses: actions/checkout@v4")
        self.assertLess(install, checkout)
        self.assertIn("fetch-depth: 0", TEST_JOB)
        self.assertIn("persist-credentials: false", TEST_JOB)
        self.assertLess(checkout, TEST_JOB.index('chown -hR "$(id -u):$(id -g)"'))
        self.assertIn("pytest --tb=short -v", TEST_JOB)

    def test_isolated_git_preflight_checks_commit_and_clean_tree(self):
        match = re.search(
            r"      - name: Vérifier le checkout Git isolé\n"
            r"        run: \|\n((?:          [^\n]*\n)+)", TEST_JOB,
        )
        self.assertIsNotNone(match)
        assert match is not None
        script = "\n".join(line[10:] for line in match.group(1).splitlines())
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            tracked = repo / "file"
            tracked.write_text("original\n")
            subprocess.run(["git", "-C", directory, "add", "file"], check=True)
            subprocess.run([
                "git", "-C", directory, "-c", "user.name=CI",
                "-c", "user.email=ci@example.invalid", "-c", "commit.gpgsign=false",
                "-c", "core.hooksPath=/dev/null", "commit", "-qm", "fixture",
            ], check=True)
            sha = subprocess.check_output(["git", "-C", directory, "rev-parse", "HEAD"], text=True).strip()
            env = dict(os.environ, GITHUB_WORKSPACE=directory, GITHUB_SHA=sha)
            def run(values: dict[str, str]) -> int:
                return subprocess.run(
                    ["sh", "-c", script], env=values, capture_output=True, check=False, timeout=30,
                ).returncode
            self.assertEqual(run(env), 0)
            self.assertNotEqual(run(env | {"GITHUB_SHA": "0" * 40}), 0)
            tracked.write_text("modified\n")
            self.assertNotEqual(run(env), 0)
            tracked.write_text("original\n")
            self.assertEqual(run(env), 0)
            self.assertNotEqual(run(env | {"GITHUB_WORKSPACE": str(repo / "missing")}), 0)

    def test_smoke_stays_strict(self):
        smoke = CI.split("\n  smoke:\n", 1)[1]
        self.assertIn('run: make smoke BUILD_COMMAND=', smoke)
        self.assertNotIn("continue-on-error:", smoke)
        self.assertNotIn("PERMISSIONS_PROBE=warn", smoke)
        self.assertIn("free -h || true", smoke)
        self.assertIn("oom-kill", smoke)
