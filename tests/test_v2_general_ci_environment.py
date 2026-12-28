"""The general CI must exercise the real Make and isolated Git contracts."""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from benchmarks.qualification_readiness import inventory
from scripts.safe_git import GitUnavailable, read_git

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

    def test_regression_uses_standalone_reviewed_checkout(self):
        step = re.search(
            r"      - name: Clone exact avec tags historiques\n        run: ([^\n]+)", TEST_JOB,
        )
        self.assertIsNotNone(step)
        assert step is not None
        self.assertLess(TEST_JOB.index("Clone exact avec tags historiques"), TEST_JOB.index("pip install"))
        for name in ("Dépendances verrouillées (--require-hashes)", "Compile tout le code", "pytest"):
            self.assertIn(
                f"      - name: {name}\n        working-directory: ${{{{ runner.temp }}}}/ci-reviewed",
                TEST_JOB,
            )
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            source = temp / "source"
            source.mkdir()

            def git(repo: Path, *args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], text=True, timeout=30,
                ).strip()

            git(source, "init", "-q")
            (source / "tracked").write_text("exact source\n")
            git(source, "add", "tracked")
            identity = ("-c", "user.name=Fixture", "-c", "user.email=ci@example.invalid",
                        "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null")
            git(source, *identity, "commit", "-qm", "fixture")
            commit = git(source, "rev-parse", "HEAD")
            git(source, *identity, "tag", "-a", "v1.0.0", "-m", "fixture release", commit)
            git(source, "tag", "v1.0.0-rc.1", commit)
            git(source, "checkout", "--detach", commit)
            git(source, "config", "--local", "extensions.worktreeConfig", "true")
            git(source, "config", "--worktree", "core.bare", "false")
            metadata = source / ".git" / "config.worktree"
            original = metadata.read_bytes()

            with self.assertRaisesRegex(GitUnavailable, "config.worktree"):
                inventory(source, "v2", {})
            env = dict(os.environ, GITHUB_WORKSPACE=str(source), RUNNER_TEMP=directory, GITHUB_SHA=commit)
            subprocess.run(["sh", "-c", step.group(1)], cwd=ROOT, env=env, check=True, timeout=60)
            destination = temp / "ci-reviewed"
            self.assertEqual(read_git(destination, "rev-parse", "--verify", "HEAD").strip(), commit)
            report = inventory(destination, "v2", {})
            self.assertEqual(report["revision"], commit)
            self.assertTrue(report["clean_worktree"])
            self.assertEqual(report["decision"], "no-go")
            self.assertEqual(git(destination, "rev-parse", "HEAD^{tree}"), git(source, "rev-parse", "HEAD^{tree}"))
            self.assertFalse(read_git(destination, "status", "--porcelain", "--untracked-files=all"))
            self.assertFalse((destination / ".git" / "config.worktree").exists())
            self.assertEqual(metadata.read_bytes(), original)
            for tag in ("v1.0.0", "v1.0.0-rc.1"):
                self.assertEqual(git(destination, "rev-parse", tag), git(source, "rev-parse", tag))

    def test_smoke_stays_strict(self):
        smoke = CI.split("\n  smoke:\n", 1)[1]
        self.assertIn('run: make smoke BUILD_COMMAND=', smoke)
        self.assertNotIn("continue-on-error:", smoke)
        self.assertNotIn("PERMISSIONS_PROBE=warn", smoke)
        self.assertIn("free -h || true", smoke)
        self.assertIn("oom-kill", smoke)
