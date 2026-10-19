"""Tests hors réseau de la porte E2E ; aucun navigateur/subprocess réel ici."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from opencode_pipeline import task_e2e as e2e
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.config_check import check_task_e2e
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.pipeline import AutocorrectOutcome, _test_commit_push


def report(root, filename="e2e/tasks/issue-12.spec.ts"):
    return {
        "config": {"rootDir": str(root)},
        "errors": [],
        "suites": [{"specs": [{"file": filename, "tests": [{
            "expectedStatus": "passed", "status": "expected",
            "results": [{"status": "passed"}],
        }]}]}],
        "stats": {"expected": 1, "unexpected": 0, "skipped": 0, "flaky": 0},
    }


class TaskE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "front"
        self.repo.mkdir()
        self.config = Config(data_dir=self.root, repos=[RepoConfig("front", "angular")],
                             task_e2e_enabled=True, task_e2e_timeout_sec=90, task_e2e_base_url="",
                             secret_scan_enabled=False, ecc_enabled=False)
        self.spec = self.repo / e2e.task_spec(12)
        self.spec.parent.mkdir(parents=True)
        self.spec.write_text("test('critère', async ({ page }) => { expect(true).toBe(true); });")
        self.cli = self.repo / "node_modules/@playwright/test/cli.js"
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("// fake CLI; jamais exécuté par ces tests")

    def test_config_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(Config().task_e2e_enabled)

    def test_config_from_env(self):
        with patch.dict(os.environ, {"TASK_E2E_ENABLED": "true", "TASK_E2E_TIMEOUT_SEC": "42",
                                    "TASK_E2E_BASE_URL": "https://preview.example"}, clear=True):
            conf = Config()
        self.assertTrue(conf.task_e2e_enabled)
        self.assertEqual(conf.task_e2e_timeout_sec, 42)
        self.assertEqual(conf.task_e2e_base_url, "https://preview.example")

    def test_url_validation(self):
        for url in ("ftp://example.com", "http://u:p@example.com", "https://example.com?token=secret",
                    "https://example.com#secret", "http://example.com:no", "http://example.com\nx",
                    "http://example.com\\x", "//example.com"):
            with self.subTest(url=url):
                self.config.task_e2e_base_url = url
                with self.assertRaises(ValueError):
                    e2e.validate_settings(self.config)

    def test_valid_urls_local_and_deployed(self):
        for url in ("", "http://127.0.0.1:4200", "https://preview.example/app"):
            self.config.task_e2e_base_url = url
            e2e.validate_settings(self.config)

    def test_bad_timeout(self):
        self.config.task_e2e_timeout_sec = 0
        with self.assertRaises(ValueError):
            e2e.validate_settings(self.config)

    def test_bad_issue_ids(self):
        for iid in (True, 0, -1, "12", "../1"):
            with self.subTest(iid=iid), self.assertRaises(ValueError):
                e2e.task_spec(iid)

    def test_prompt_scoped_to_angular_enabled(self):
        self.assertIn("issue-12.spec.ts", e2e.augment_task_prompt("critères", self.config, "angular", 12))
        self.assertEqual(e2e.augment_task_prompt("critères", self.config, "node", 12), "critères")
        self.config.task_e2e_enabled = False
        self.assertEqual(e2e.augment_task_prompt("critères", self.config, "angular", 12), "critères")

    def test_seal_missing_and_empty(self):
        self.spec.unlink()
        with self.assertRaises(ValueError):
            e2e.seal_specs(self.repo, [12])
        self.spec.touch()
        with self.assertRaises(ValueError):
            e2e.seal_specs(self.repo, [12])

    def test_no_tasks(self):
        with self.assertRaises(ValueError):
            e2e.seal_specs(self.repo, [])

    def test_symlink_refused(self):
        other = self.root / "external.spec.ts"
        other.write_text("test")
        self.spec.unlink()
        self.spec.symlink_to(other)
        with self.assertRaises(ValueError):
            e2e.seal_specs(self.repo, [12])

    def test_valid_nested_report(self):
        value = report(self.repo)
        value["suites"] = [{"suites": value["suites"]}]
        self.assertEqual(e2e.validate_report(json.dumps(value), self.repo, [e2e.task_spec(12)]), 1)

    def test_report_absolute_spec(self):
        value = report(self.repo, str(self.spec))
        self.assertEqual(e2e.validate_report(json.dumps(value), self.repo, [e2e.task_spec(12)]), 1)

    def test_report_expected_failure_and_skip_rejected(self):
        for status, expected in (("skipped", "passed"), ("failed", "failed"), ("timedOut", "passed")):
            value = report(self.repo)
            test = value["suites"][0]["specs"][0]["tests"][0]
            test["expectedStatus"] = expected
            test["results"][0]["status"] = status
            with self.subTest(status=status), self.assertRaises(ValueError):
                e2e.validate_report(json.dumps(value), self.repo, [e2e.task_spec(12)])

    def test_flaky_report_rejected(self):
        value = report(self.repo)
        value["stats"]["flaky"] = 1
        with self.assertRaises(ValueError):
            e2e.validate_report(json.dumps(value), self.repo, [e2e.task_spec(12)])

    def test_no_tests_or_missing_task_rejected(self):
        value = report(self.repo)
        value["suites"] = []
        with self.assertRaises(ValueError):
            e2e.validate_report(json.dumps(value), self.repo, [e2e.task_spec(12)])
        with self.assertRaises(ValueError):
            e2e.validate_report(json.dumps(report(self.repo)), self.repo, [e2e.task_spec(12), e2e.task_spec(13)])

    def test_wrong_file_or_outside_rejected(self):
        for filename in ("e2e/tasks/issue-13.spec.ts", "../outside.spec.ts"):
            with self.subTest(filename=filename), self.assertRaises(ValueError):
                e2e.validate_report(json.dumps(report(self.repo, filename)), self.repo, [e2e.task_spec(12)])

    def test_invalid_report_fails_closed(self):
        for output in ("not json", "[]", "{}", json.dumps({**report(self.repo), "errors": ["failure"]})):
            with self.subTest(output=output), self.assertRaises(ValueError):
                e2e.validate_report(output, self.repo, [e2e.task_spec(12)])

    def test_check_config(self):
        self.assertTrue(all(item.ok for item in check_task_e2e(self.config)))
        self.cli.unlink()
        self.assertFalse(all(item.ok for item in check_task_e2e(self.config)))

    def test_check_config_non_angular(self):
        self.config.repos = [RepoConfig("back", "node")]
        self.assertFalse(check_task_e2e(self.config)[0].ok)

    def test_success_command_and_clean_env(self):
        sealed = e2e.seal_specs(self.repo, [12])
        self.config.task_e2e_base_url = "https://preview.example"
        with patch.dict(os.environ, {"GITLAB_TOKEN": "fake-git", "TELEGRAM_BOT_TOKEN": "fake-tg",
                                    "LOG_VIEWER_PASSWORD": "fake-pass", "PLAYWRIGHT_JSON_OUTPUT_FILE": "wrong"}), \
             patch.object(e2e, "run", return_value=CmdResult(0, json.dumps(report(self.repo)), "")) as run:
            result = e2e.run_task_e2e(self.config, self.repo, sealed)
        self.assertTrue(result.ok, result.stderr)
        args, kwargs = run.call_args
        self.assertEqual(args[0][:3], ["node", str(self.cli), "test"])
        self.assertNotIn("npx", args[0])
        self.assertIn("--forbid-only", args[0])
        self.assertIn("--retries=0", args[0])
        self.assertIn("--reporter=json", args[0])
        self.assertEqual(kwargs["timeout"], 90)
        env = kwargs["env"]
        self.assertEqual(env["TASK_E2E_BASE_URL"], "https://preview.example")
        self.assertEqual(env["CI"], "true")
        self.assertEqual(env["PLAYWRIGHT_JSON_OUTPUT_FILE"], "")
        for key in ("GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "LOG_VIEWER_PASSWORD"):
            self.assertNotIn(key, env)
        logs = list(self.config.log_dir.glob("run-*-task-e2e-*.log"))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].stat().st_mode & 0o777, 0o600)

    def test_agent_transmits_e2e_controls_even_if_inherited(self):
        from opencode_pipeline.agent_runner import env_overrides
        values = {"CI": "true", "TASK_E2E_BASE_URL": "", "PLAYWRIGHT_JSON_OUTPUT_FILE": "",
                  "PLAYWRIGHT_JSON_OUTPUT_NAME": "", "PLAYWRIGHT_JSON_OUTPUT_DIR": ""}
        kept, denied = env_overrides(values, values)
        self.assertEqual(kept, values)
        self.assertEqual(denied, [])

    def test_result_failure(self):
        # Lot 37 : un timeout (ou tout run sans rapport exploitable) = « n'a pas pu
        # s'exécuter » (code 2), et non « un test échoue ».
        sealed = e2e.seal_specs(self.repo, [12])
        with patch.object(e2e, "run", return_value=CmdResult(124, "", "timeout")):
            result = e2e.run_task_e2e(self.config, self.repo, sealed)
        self.assertEqual(result.exit_code, e2e.E2E_UNAVAILABLE_EXIT_CODE)
        self.assertEqual(e2e.e2e_status(result), "unavailable")
        self.assertIn("non exécuté", result.stderr)

    def test_missing_cli_no_run(self):
        self.cli.unlink()
        with patch.object(e2e, "run") as run:
            self.assertFalse(e2e.run_task_e2e(self.config, self.repo, e2e.seal_specs(self.repo, [12])).ok)
        run.assert_not_called()

    def test_modified_spec_before_or_during_run_blocks(self):
        sealed = e2e.seal_specs(self.repo, [12])
        self.spec.write_text("weakened")
        with patch.object(e2e, "run") as run:
            self.assertFalse(e2e.run_task_e2e(self.config, self.repo, sealed).ok)
        run.assert_not_called()
        sealed = e2e.seal_specs(self.repo, [12])

        def fake_run(*args, **kwargs):
            self.spec.write_text("changed during tests")
            return CmdResult(0, json.dumps(report(self.repo)), "")
        with patch.object(e2e, "run", side_effect=fake_run):
            self.assertFalse(e2e.run_task_e2e(self.config, self.repo, sealed).ok)

    def _flow(self, e2e_result):
        gitlab, telegram = MagicMock(), MagicMock()
        with patch("opencode_pipeline.pipeline._test_with_autocorrect",
                   return_value=AutocorrectOutcome(CmdResult(0, "", ""), 0)), \
             patch("opencode_pipeline.pipeline.run_task_e2e", return_value=e2e_result) as run_e2e, \
             patch("opencode_pipeline.pipeline.has_changes", return_value=True), \
             patch("opencode_pipeline.pipeline.excluded_untracked_files", return_value=[]), \
             patch("opencode_pipeline.pipeline.scan_staged_secrets", return_value=None), \
             patch("opencode_pipeline.pipeline.run_ecc_checks", return_value=None), \
             patch("opencode_pipeline.pipeline.commit_and_push", return_value=CmdResult(0, "", "")) as push:
            result = _test_commit_push(self.config, gitlab, telegram, ["front"], "feat_test",
                                      [{"row_number": 12, "repos": ["front"], "description": "tâche"}])
        return result, gitlab, push, run_e2e

    def test_flow_e2e_failure_blocks_push_and_mr(self):
        result, gitlab, push, run_e2e = self._flow(CmdResult(1, "", "échec"))
        self.assertEqual(result[0]["status"], "task_e2e_failed")
        push.assert_not_called()
        gitlab.create_merge_request.assert_not_called()
        run_e2e.assert_called_once()
        self.assertTrue(any("status::error" in call.args for call in gitlab.set_status.call_args_list))

    def test_flow_success_in_mr(self):
        result, gitlab, push, run_e2e = self._flow(CmdResult(0, "E2E confirmé", ""))
        self.assertEqual(result[0]["status"], "mr_created")
        push.assert_called_once()
        run_e2e.assert_called_once()
        self.assertIn("E2E confirmé", gitlab.create_merge_request.call_args.args[4])

    def test_flow_disabled_no_e2e(self):
        self.config.task_e2e_enabled = False
        result, _, push, run_e2e = self._flow(CmdResult(1, "", "ne doit pas être appelé"))
        self.assertEqual(result[0]["status"], "mr_created")
        run_e2e.assert_not_called()
        push.assert_called_once()

    def test_flow_missing_spec_blocks_without_runner(self):
        # Lot 37 : une spec absente est un E2E « non exécuté » (pas un test en échec).
        self.spec.unlink()
        result, gitlab, push, run_e2e = self._flow(CmdResult(0, "OK", ""))
        self.assertEqual(result[0]["status"], "task_e2e_unavailable")
        run_e2e.assert_not_called()
        push.assert_not_called()
        gitlab.create_merge_request.assert_not_called()

    def test_two_tasks_both_must_pass(self):
        second = self.repo / e2e.task_spec(13)
        second.write_text("test")
        value = report(self.repo)
        other = report(self.repo, e2e.task_spec(13))["suites"][0]
        value["suites"].append(other)
        value["stats"]["expected"] = 2
        sealed = e2e.seal_specs(self.repo, [12, 13])
        with patch.object(e2e, "run", return_value=CmdResult(0, json.dumps(value), "")) as run:
            result = e2e.run_task_e2e(self.config, self.repo, sealed)
        self.assertTrue(result.ok, result.stderr)
        self.assertIn("12", run.call_args.args[0][3])
        self.assertIn("13", run.call_args.args[0][4])
        self.assertNotEqual(run.call_args.args[0][3], run.call_args.args[0][4])

    def test_flow_unit_autocorrection_cannot_alter_task_spec(self):
        gitlab, telegram = MagicMock(), MagicMock()

        def fake_autocorrect(*args, **kwargs):
            self.spec.write_text("assertion supprimée")
            return AutocorrectOutcome(CmdResult(0, "", ""), 1)
        with patch("opencode_pipeline.pipeline._test_with_autocorrect", side_effect=fake_autocorrect), \
             patch.object(e2e, "run") as run, \
             patch("opencode_pipeline.pipeline.commit_and_push") as push:
            result = _test_commit_push(self.config, gitlab, telegram, ["front"], "feat_test",
                                      [{"row_number": 12, "repos": ["front"], "description": "tâche"}])
        # Lot 37 : une spec falsifiée détectée au scellage = E2E non exécuté (code 2).
        self.assertEqual(result[0]["status"], "task_e2e_unavailable")
        run.assert_not_called()
        push.assert_not_called()

    def test_flow_prompt_gets_issue_number(self):
        from opencode_pipeline.pipeline import _run_tasks
        gitlab, telegram = MagicMock(), MagicMock()
        task = {"row_number": 12, "Repo": "front", "Groupe": "", "Description": "critères", "Prompt": "parcours"}
        with patch("opencode_pipeline.pipeline._run_task_guarded", return_value=(0, "OK")) as ai, \
             patch("opencode_pipeline.pipeline.scan_repo", return_value=None):
            _, results = _run_tasks(self.config, gitlab, telegram, [task], ["front"], "feat_test")
        self.assertTrue(results[0]["success"])
        self.assertIn("e2e/tasks/issue-12.spec.ts", ai.call_args.args[1])

    def test_zero_exit_with_invalid_report_fails(self):
        sealed = e2e.seal_specs(self.repo, [12])
        with patch.object(e2e, "run", return_value=CmdResult(0, "succès selon IA", "")):
            self.assertFalse(e2e.run_task_e2e(self.config, self.repo, sealed).ok)

    def test_flow_units_fail_no_e2e(self):
        gitlab, telegram = MagicMock(), MagicMock()
        with patch("opencode_pipeline.pipeline._test_with_autocorrect",
                   return_value=AutocorrectOutcome(CmdResult(1, "", "unit fail"), 0)), \
             patch("opencode_pipeline.pipeline.run_task_e2e") as run_e2e, \
             patch("opencode_pipeline.pipeline.commit_and_push") as push:
            result = _test_commit_push(self.config, gitlab, telegram, ["front"], "feat_test",
                                      [{"row_number": 12, "repos": ["front"], "description": "tâche"}])
        self.assertEqual(result[0]["status"], "tests_failed")
        run_e2e.assert_not_called()
        push.assert_not_called()
