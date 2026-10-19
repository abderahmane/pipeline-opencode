"""Preuves E2E et GitLab hors réseau ; aucun vrai navigateur ni upload."""
from __future__ import annotations

import json
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

from opencode_pipeline import task_e2e as e2e
from opencode_pipeline import task_e2e_evidence as evidence
from opencode_pipeline.config import Config, RepoConfig
from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.gitlab_client import GitLabClient, GitLabError
from opencode_pipeline.pipeline import AutocorrectOutcome, _test_commit_push


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def png(metadata=False, width=1, height=1):
    data = evidence.PNG_SIGNATURE + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    if metadata:
        data += chunk(b"tEXt", b"secret\x00must not be uploaded")
    return data + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff")) + chunk(b"IEND", b"")


def report(repo, path, iid=12, status="failed"):
    return json.dumps({"config": {"rootDir": str(repo)}, "errors": [], "suites": [{
        "specs": [{"file": e2e.task_spec(iid), "tests": [{
            "expectedStatus": "passed", "status": "unexpected", "results": [{
                "status": status, "attachments": [{"name": "screenshot", "contentType": "image/png", "path": str(path)}],
            }],
        }]}],
    }], "stats": {"expected": 0, "unexpected": 1, "skipped": 0, "flaky": 0}})


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "front"
        self.repo.mkdir()
        self.output = self.root / "current-output"
        self.output.mkdir()
        self.image = self.output / "failure.png"
        self.image.write_bytes(png(True))
        self.config = Config(data_dir=self.root, repos=[RepoConfig("front", "angular")],
                             task_e2e_enabled=True, task_e2e_screenshots_enabled=True, dry_run=False,
                             secret_scan_enabled=False, ecc_enabled=False)
        self.gitlab = MagicMock()
        self.gitlab.dry_run = False
        self.gitlab.upload_png.return_value = "/uploads/" + "a" * 32 + "/e2e-issue-12-1.png"
        spec = self.repo / e2e.task_spec(12)
        spec.parent.mkdir(parents=True)
        spec.write_text("test")
        cli = self.repo / "node_modules/@playwright/test/cli.js"
        cli.parent.mkdir(parents=True)
        cli.write_text("// mocked")

    def collect(self, output=None, selected=None):
        return evidence.collect_screenshots(output or report(self.repo, self.image), self.repo,
                                            selected or [e2e.task_spec(12)], self.output)

    def result(self):
        return evidence.TaskE2EResult(CmdResult(1, "", "échec"), {12: [evidence.Screenshot(png(True))]})

    def test_default_and_env(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(Config().task_e2e_screenshots_enabled)
        with patch.dict(os.environ, {"TASK_E2E_SCREENSHOTS_ENABLED": "true"}, clear=True):
            self.assertTrue(Config().task_e2e_screenshots_enabled)

    def test_png_metadata_removed(self):
        self.assertEqual(evidence.clean_png(png(True)), png())
        self.assertNotIn(b"secret", evidence.clean_png(png(True)))

    def test_png_invalid_crc_and_truncation(self):
        for data in (b"", b"not png", png()[:-1], png() + b"x", png()[:35] + b"x" + png()[36:]):
            with self.subTest(data=data[:20]), self.assertRaises(ValueError):
                evidence.clean_png(data)

    def test_png_size_dimensions_and_unknown_critical(self):
        for data in (png(width=0), png(width=4097), png(width=3000, height=3000),
                     png()[:-12] + chunk(b"FAKE", b"x") + chunk(b"IEND", b""),
                     png() + b"x" * evidence.MAX_BYTES):
            with self.assertRaises(ValueError):
                evidence.clean_png(data)

    def test_png_no_pixels_and_duplicate_header(self):
        data = png()
        for invalid in (data[:33] + chunk(b"IEND", b""), data[:33] + data[8:]):
            with self.assertRaises(ValueError):
                evidence.clean_png(invalid)

    def test_safe_regular_file(self):
        value = evidence.read_screenshot(self.output, str(self.image))
        self.assertEqual(value.data, png())

    def test_outside_and_traversal_refused(self):
        for filename in (str(self.root / "outside.png"), "../outside.png", str(self.output / "../outside.png")):
            with self.subTest(filename=filename), self.assertRaises((OSError, ValueError)):
                evidence.read_screenshot(self.output, filename)

    def test_wrong_extension_and_empty_refused(self):
        wrong = self.output / "x.txt"
        wrong.write_bytes(png())
        self.image.write_bytes(b"")
        for file in (self.image, wrong):
            with self.assertRaises(ValueError):
                evidence.read_screenshot(self.output, str(file))

    def test_symlink_and_parent_symlink_refused(self):
        link = self.output / "link.png"
        link.symlink_to(self.image)
        parent = self.output / "alias"
        parent.symlink_to(self.output, target_is_directory=True)
        for file in (link, parent / "failure.png"):
            with self.assertRaises((OSError, ValueError)):
                evidence.read_screenshot(self.output, str(file))

    def test_hardlink_refused(self):
        # Simuler st_nlink=2 : Pyodide ne fournit pas os.link.
        original = os.fstat
        def linked_stat(fd):
            info = original(fd)
            values = list(info)
            values[3] = 2
            return os.stat_result(values)
        with patch.object(evidence.os, "fstat", side_effect=linked_stat), self.assertRaises(ValueError):
            evidence.read_screenshot(self.output, str(self.image))

    def test_collection_correct_issue_and_metadata(self):
        found = self.collect()
        self.assertEqual(list(found), [12])
        self.assertEqual(found[12][0].data, png())

    def test_collection_two_tasks_not_cross_assigned(self):
        one = json.loads(report(self.repo, self.image))
        second = self.output / "second.png"
        second.write_bytes(png(width=2))
        one["suites"].extend(json.loads(report(self.repo, second, iid=13))["suites"])
        found = self.collect(json.dumps(one), [e2e.task_spec(12), e2e.task_spec(13)])
        self.assertEqual(found[12][0].data, png())
        self.assertEqual(found[13][0].data, png(width=2))

    def test_collection_wrong_issue_ignored(self):
        self.assertEqual(self.collect(report(self.repo, self.image, iid=13)), {})

    def test_collection_only_failed_and_timeout(self):
        for status in ("passed", "skipped", "interrupted"):
            self.assertEqual(self.collect(report(self.repo, self.image, status=status)), {})
        self.assertTrue(self.collect(report(self.repo, self.image, status="timedOut")))

    def test_collection_expected_failure_ignored(self):
        value = json.loads(report(self.repo, self.image))
        value["suites"][0]["specs"][0]["tests"][0]["expectedStatus"] = "failed"
        self.assertEqual(self.collect(json.dumps(value)), {})

    def test_collection_invalid_report_no_stale_files(self):
        for value in ("{}", "[]", "not json", '{"config":'):
            self.assertEqual(self.collect(value), {})

    def test_collection_path_outside_ignored(self):
        self.assertEqual(self.collect(report(self.repo, self.root / "outside.png")), {})

    def test_collection_mime_and_attachment_name(self):
        for key, value in (("contentType", "image/svg+xml"), ("name", "trace"), ("path", None)):
            doc = json.loads(report(self.repo, self.image))
            doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"][0][key] = value
            self.assertEqual(self.collect(json.dumps(doc)), {})

    def test_collection_duplicate_and_cap(self):
        doc = json.loads(report(self.repo, self.image))
        attachments = doc["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
        attachments *= 4
        self.assertEqual(len(self.collect(json.dumps(doc))[12]), 1)
        with patch.object(evidence, "read_screenshot", side_effect=[
                evidence.Screenshot(png(width=i)) for i in range(1, 5)]):
            self.assertEqual(len(self.collect(json.dumps(doc))[12]), 3)

    def test_publish_upload_and_inline_note(self):
        result = self.result()
        evidence.publish_e2e_note(self.config, self.gitlab, 12, "E2E fail", result)
        args = self.gitlab.upload_png.call_args.args
        self.assertEqual(args, (self.config.tasks_project, "e2e-issue-12-1.png", png()))
        self.assertIn("![Capture E2E", self.gitlab.post_note.call_args.args[2])
        self.assertFalse(result.ok)

    def test_publish_other_issue_no_wrong_capture(self):
        evidence.publish_e2e_note(self.config, self.gitlab, 13, "échec", self.result())
        self.gitlab.upload_png.assert_not_called()
        self.assertIn("Aucune capture", self.gitlab.post_note.call_args.args[2])

    def test_publish_no_capture_and_success(self):
        evidence.publish_e2e_note(self.config, self.gitlab, 12, "échec", CmdResult(1, "", ""))
        self.gitlab.upload_png.assert_not_called()
        self.assertIn("Aucune capture", self.gitlab.post_note.call_args.args[2])
        self.gitlab.reset_mock()
        evidence.publish_e2e_note(self.config, self.gitlab, 12, "succès", CmdResult(0, "ok", ""))
        self.gitlab.upload_png.assert_not_called()
        self.assertEqual(self.gitlab.post_note.call_args.args[2], "succès")

    def test_publish_disabled(self):
        self.config.task_e2e_screenshots_enabled = False
        evidence.publish_e2e_note(self.config, self.gitlab, 12, "note", self.result())
        self.gitlab.upload_png.assert_not_called()
        self.assertEqual(self.gitlab.post_note.call_args.args[2], "note")

    def test_dry_run_both_sources(self):
        for config_dry, client_dry in ((True, False), (False, True)):
            self.config.dry_run = config_dry
            self.gitlab.dry_run = client_dry
            evidence.publish_e2e_note(self.config, self.gitlab, 12, "note", self.result())
        self.gitlab.upload_png.assert_not_called()
        self.gitlab.post_note.assert_not_called()

    def test_upload_failure_does_not_change_failure(self):
        self.gitlab.upload_png.side_effect = RuntimeError("TOKEN SECRET RESPONSE")
        result = self.result()
        evidence.publish_e2e_note(self.config, self.gitlab, 12, "échec", result)
        note = self.gitlab.post_note.call_args.args[2]
        self.assertIn("reste en échec", note)
        self.assertNotIn("TOKEN", note)
        self.assertFalse(result.ok)

    def test_invalid_png_not_uploaded(self):
        result = evidence.TaskE2EResult(CmdResult(1, "", ""), {12: [evidence.Screenshot(b"invalid")]})
        evidence.publish_e2e_note(self.config, self.gitlab, 12, "note", result)
        self.gitlab.upload_png.assert_not_called()
        self.gitlab.post_note.assert_called_once()

    def test_runner_current_output_and_clean_environment(self):
        def run(cmd, **kwargs):
            output = Path(cmd[cmd.index("--output") + 1])
            self.assertTrue(output.is_dir())
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            image = output / "failure.png"
            image.write_bytes(png(True))
            for secret in ("GITLAB_TOKEN", "TELEGRAM_BOT_TOKEN", "AGENT_RUNNER_TOKEN"):
                self.assertNotIn(secret, kwargs["env"])
            return CmdResult(1, report(self.repo, image), "")
        with patch.object(e2e, "run", side_effect=run):
            result = e2e.run_task_e2e(self.config, self.repo, e2e.seal_specs(self.repo, [12]))
        self.assertIsInstance(result, evidence.TaskE2EResult)
        self.assertEqual(result.screenshots[12][0].data, png())
        self.assertFalse(result.ok)

    def test_pipeline_upload_failure_still_blocks_push(self):
        gitlab, telegram = self.gitlab, MagicMock()
        gitlab.upload_png.side_effect = RuntimeError("network failure")
        with patch("opencode_pipeline.pipeline._test_with_autocorrect",
                   return_value=AutocorrectOutcome(CmdResult(0, "", ""), 0)), \
             patch("opencode_pipeline.pipeline.run_task_e2e", return_value=self.result()), \
             patch("opencode_pipeline.pipeline.commit_and_push") as push:
            results = _test_commit_push(self.config, gitlab, telegram, ["front"], "branch",
                                       [{"row_number": 12, "repos": ["front"], "description": "test"}])
        self.assertEqual(results[0]["status"], "task_e2e_failed")
        push.assert_not_called()
        gitlab.create_merge_request.assert_not_called()
        notes = [call.args[2] for call in gitlab.post_note.call_args_list]
        self.assertTrue(any("reste en échec" in note for note in notes))

    def test_prompt_mentions_screenshot_only_when_enabled(self):
        self.assertIn("only-on-failure", e2e.augment_task_prompt("task", self.config, "angular", 12))
        self.config.task_e2e_screenshots_enabled = False
        self.assertNotIn("only-on-failure", e2e.augment_task_prompt("task", self.config, "angular", 12))


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.client = GitLabClient("fake-test-token", dry_run=False)
        self.session = MagicMock()
        self.client.session = self.session
        self.response = self.session.post.return_value
        self.response.status_code = 201
        self.url = "/uploads/" + "b" * 32 + "/e2e-issue-12-1.png"
        self.response.json.return_value = {"url": self.url, "markdown": "untrusted"}

    def test_endpoint_multipart_redirect_disabled(self):
        self.assertEqual(self.client.upload_png("group/tasks", "e2e-issue-12-1.png", png()), self.url)
        args, kwargs = self.session.post.call_args
        self.assertTrue(args[0].endswith("/projects/group%2Ftasks/uploads"))
        self.assertEqual(kwargs["files"]["file"], ("e2e-issue-12-1.png", png(), "image/png"))
        self.assertFalse(kwargs["allow_redirects"])

    def test_dry_run_no_request(self):
        self.client.dry_run = True
        self.assertEqual(self.client.upload_png("g/tasks", "e2e-issue-12-1.png", png()), "")
        self.session.post.assert_not_called()

    def test_invalid_names_and_data(self):
        for filename, data in (("../x.png", png()), ("e2e-issue-12-4.png", png()),
                               ("e2e-issue-12-1.png", b"bad"),
                               ("e2e-issue-12-1.png", png() + b"x" * evidence.MAX_BYTES)):
            with self.assertRaises(GitLabError):
                self.client.upload_png("group/tasks", filename, data)
        self.session.post.assert_not_called()

    def test_response_url_injection_refused(self):
        for url in ("https://evil.example/x", "//evil.example/x", "/uploads/../x.png",
                    self.url + "?key=secret", self.url + "#x", "/uploads/" + "b" * 32 + "/other.png", None):
            self.response.json.return_value = {"url": url}
            with self.subTest(url=url), self.assertRaises(GitLabError):
                self.client.upload_png("group/tasks", "e2e-issue-12-1.png", png())

    def test_redirect_rejected(self):
        self.response.status_code = 302
        with self.assertRaises(GitLabError):
            self.client.upload_png("group/tasks", "e2e-issue-12-1.png", png())
        self.session.post.assert_called_once()
