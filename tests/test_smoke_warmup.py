"""Échauffement consultatif du build V1 : délai, diagnostic et échec fermé."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import smoke_test


class TestSmokeWarmup(unittest.TestCase):
    def run_warmup(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = smoke_test.main(list(args))
        return result, output.getvalue()

    def test_invalid_timeout_never_launches(self) -> None:
        for bad in ("", "0", "601", "-1", "1.5", "abc", "１２", "9" * 1000):
            with self.subTest(timeout=bad), patch(
                "opencode_pipeline.procgroup.run_in_process_group"
            ) as run:
                rc, output = self.run_warmup("--warmup", bad)
                self.assertEqual(rc, 1)
                self.assertIn("entre 1 et 600", output)
                run.assert_not_called()

    def test_missing_or_extra_argument_rejected(self) -> None:
        with patch("opencode_pipeline.procgroup.run_in_process_group") as run:
            self.assertEqual(self.run_warmup("--warmup")[0], 1)
            self.assertEqual(self.run_warmup("--warmup", "180", "extra")[0], 1)
            run.assert_not_called()

    def test_fixed_diagnostics_for_exit_timeout_or_missing(self) -> None:
        for outcome, expected in (
            (subprocess.CompletedProcess([], 0), "OK"),
            (subprocess.CompletedProcess([], 3), "EXIT code=3"),
            (subprocess.CompletedProcess([], -9), "EXIT code=-9"),
            (subprocess.TimeoutExpired(["opencode"], 1, output=b"SECRET"), "TIMEOUT"),
            (FileNotFoundError("SECRET"), "LAUNCH_ERROR"),
        ):
            with self.subTest(expected=expected), patch(
                "opencode_pipeline.procgroup.run_in_process_group"
            ) as run:
                if isinstance(outcome, Exception):
                    run.side_effect = outcome
                else:
                    run.return_value = outcome
                rc, output = self.run_warmup("--warmup", "1")
                self.assertEqual(rc, 0)
                self.assertIn("START timeout=1s", output)
                self.assertIn(expected, output)
                self.assertIn("elapsed=", output)
                self.assertNotIn("SECRET", output)
                run.assert_called_once_with(
                    ["opencode", "debug", "config"], timeout=1,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )

    @unittest.skipUnless(os.name == "posix", "test du groupe POSIX")
    def test_real_timeout_of_fake_cli(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "opencode"
            fake.write_text("#!/bin/sh\necho SECRET\necho SECRET >&2\nexec sleep 60\n")
            fake.chmod(0o700)
            with patch.dict(os.environ, {"PATH": directory + os.pathsep + os.environ["PATH"]}):
                rc, output = self.run_warmup("--warmup", "1")
            self.assertEqual(rc, 0)
            self.assertIn("TIMEOUT", output)
            self.assertNotIn("SECRET", output)

    @unittest.skipUnless(os.name == "posix" and shutil.which("git"), "POSIX et git requis")
    def test_full_smoke_restores_before_any_tool_initialization(self) -> None:
        # Un --version qui initialise le dossier de données peut rendre la
        # restauration tardive inopérante, même sans préchauffage complet.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            warm = root / "warm"
            data = warm / ".local/share/opencode"
            data.mkdir(parents=True)
            (data / "initialise").write_text("chaud", encoding="utf-8")
            fake = root / "opencode"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                "data = Path.home() / '.local/share/opencode'\n"
                "if sys.argv[1:] == ['--version']:\n"
                "    data.mkdir(parents=True, exist_ok=True)\n"
                "    print('fake version')\n"
                "    sys.exit(0)\n"
                "if not (data / 'initialise').is_file():\n"
                "    sys.exit(1)\n"
                "print(os.environ['OPENCODE_CONFIG_CONTENT'])\n",
                encoding="utf-8",
            )
            fake.chmod(0o700)
            settings = {
                "HOME": str(root / "cold"),
                "OPENCODE_WARM_HOME": str(warm),
                "PATH": directory + os.pathsep + os.environ["PATH"],
                "OPENCODE_RUNTIME": "v1",
                "OPENCODE_CONFIG_CONTENT": "{}",
                "AGENT_PERMISSIONS_ENABLED": "true",
                "AGENT_ALLOW_GIT_WRITE": "false",
            }
            with patch.dict(os.environ, settings):
                # Reproduire l'ancien ordre : --version, puis restauration.
                subprocess.run([str(fake), "--version"], check=True, capture_output=True)
                self.assertIsNone(smoke_test.restore_warm_home())
                self.assertFalse(smoke_test.run_permission_probe(strict=True))

                # Nouveau HOME jetable : l'entrée réelle de main([]) doit
                # restaurer avant même de chercher le premier outil.
                os.environ["HOME"] = str(root / "fresh")
                class StopBeforeTools(Exception):
                    pass

                with patch("smoke_test.shutil.which", side_effect=StopBeforeTools):
                    with self.assertRaises(StopBeforeTools):
                        smoke_test.main([])
                marker = Path(os.environ["HOME"]) / ".local/share/opencode/initialise"
                self.assertEqual(marker.read_text(encoding="utf-8"), "chaud")

                # Même binaire et deux vraies sondes de permissions, désormais
                # avec l'archive restaurée. Aucun fournisseur ni réseau.
                subprocess.run([str(fake), "--version"], check=True, capture_output=True)
                self.assertTrue(smoke_test.run_permission_probe(strict=True))

    def test_strict_permissions_failure_still_fails(self) -> None:
        with patch("smoke_test.run_permission_probe", return_value=False) as probe:
            self.assertEqual(smoke_test.main(["--permissions", "--mode", "strict"]), 1)
            probe.assert_called_once_with(strict=True)

    @unittest.skipUnless(shutil.which("make"), "make absent")
    def test_make_forwarding_and_strict_default(self) -> None:
        root = Path(__file__).resolve().parent.parent
        if not (root / "Makefile").is_file():
            self.skipTest("Makefile absent de l'image de test")
        env = dict(os.environ)
        env.pop("OPENCODE_WARMUP_SECONDS", None)
        command = ["make", "-n", "smoke", "BUILD_COMMAND=echo BUILD-X"]
        for value in (None, "240"):
            with self.subTest(value=value):
                if value is not None:
                    env["OPENCODE_WARMUP_SECONDS"] = value
                result = subprocess.run(
                    command, cwd=root, env=env, capture_output=True, text=True, check=True,
                )
                self.assertIn("--build-arg PERMISSIONS_PROBE=strict -t", result.stdout)
                self.assertEqual("--build-arg OPENCODE_WARMUP_SECONDS " in result.stdout, value is not None)
                self.assertIn("docker run --rm --read-only", result.stdout)


if __name__ == "__main__":
    unittest.main()
