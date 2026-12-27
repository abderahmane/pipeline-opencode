import hashlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from scripts import v2_ext_audit_handoff as h
from scripts import v2_ext_independent_audit as a
from scripts.v2_ext_release_preflight import REQUIREMENTS


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "tests").mkdir()
        p = self.root / "tests/test_sample.py"
        p.write_text("pass\n")
        self.manifest = {
            "files": {
                "tests/test_sample.py": hashlib.sha256(p.read_bytes()).hexdigest()
            },
            "groups": [{"modules": ["test_sample"], "expected": 1}],
        }
        self.report = {
            "schema": "v3.29-isolated-qualification/1",
            "status": "completed",
            "scope": "V2.15–V2.29 isolated candidate",
            "source_unchanged": True,
            "python_syntax_passed": True,
            "javascript_syntax_passed": True,
            "local_preflight_passed": True,
            "production_ready": False,
            "publication_authorized": False,
            "release_status": "BLOCKED",
            "test_groups": [
                {
                    "modules": ["test_sample"],
                    "expected": 1,
                    "summary": [1, 0, 0],
                    "exit_code": 0,
                    "passed": True,
                    "failure": None,
                    "log": "Ran 1 test in 0.001s\n\nOK\n",
                }
            ],
            "unverified_release_requirements": [
                *REQUIREMENTS,
                "complete_configurability",
                "real_runner_integration",
            ],
        }
        self.cfg = h.Config(enabled=True)
        self.key = Ed25519PrivateKey.generate()
        self.audit = a.Controller(
            a.Config(
                enabled=True,
                reviewer_id="external",
                model="claude-review",
                public_key_hex=self.key.public_key()
                .public_bytes(Encoding.Raw, PublicFormat.Raw)
                .hex(),
            )
        )
        self.bridge = h.Handoff(self.cfg, self.audit)

    def packet(self):
        return h.build(self.root, self.manifest, self.report, self.cfg)

    def prepare(self):
        return self.bridge.prepare(
            self.root, self.manifest, self.report, now=100, authorized=True
        )

    def accept(self, p):
        q = p["request"]
        r = {
            "schema": "v3-audit-report/1",
            "request_sha256": a.digest(q),
            "reviewer_id": q["reviewer_id"],
            "model": q["model"],
            "completed_at": 101,
            "checks": {s: "pass" for s in q["scopes"]},
            "findings": [],
        }
        return self.bridge.accept(
            self.root,
            self.manifest,
            self.report,
            r,
            self.key.sign(a.canonical(r)).hex(),
            now=102,
            authorized=True,
        )

    def test_packet(self):
        p = self.packet()
        self.assertEqual(p["tests_reported_passed"], 1)
        self.assertFalse(p["independent_review_executed"])
        self.assertEqual(p["release_status"], "BLOCKED")

    def test_disabled(self):
        with self.assertRaises(ValueError):
            h.build(self.root, self.manifest, self.report, h.Config())

    def test_config(self):
        for kwargs in (
            {"enabled": 1},
            {"max_files": 0},
            {"max_report_bytes": 0},
            {"max_file_bytes": True},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                h.Config(**kwargs)

    def test_unknown_config(self):
        with self.assertRaises(ValueError):
            h.Config.from_mapping({"unknown": 1})

    def test_modified_file(self):
        (self.root / "tests/test_sample.py").write_text("changed")
        with self.assertRaises(ValueError):
            self.packet()

    def test_extra_file(self):
        (self.root / "extra").touch()
        with self.assertRaises(ValueError):
            self.packet()

    def test_budget(self):
        with self.assertRaises(ValueError):
            h.build(
                self.root,
                self.manifest,
                self.report,
                replace(self.cfg, max_file_bytes=1),
            )

    def test_report_budget(self):
        with self.assertRaises(ValueError):
            h.build(
                self.root,
                self.manifest,
                self.report,
                replace(self.cfg, max_report_bytes=1),
            )

    def test_bad_summary(self):
        self.report["test_groups"][0]["summary"] = [1, 0, 1]
        with self.assertRaises(ValueError):
            self.packet()

    def test_bad_log(self):
        self.report["test_groups"][0]["log"] = "not run"
        with self.assertRaises(ValueError):
            self.packet()

    def test_missing_group(self):
        self.report["test_groups"] = []
        with self.assertRaises(ValueError):
            self.packet()

    def test_false_pass(self):
        self.report["production_ready"] = True
        with self.assertRaises(ValueError):
            self.packet()

    def test_missing_blocker(self):
        self.report["unverified_release_requirements"].remove(
            "independent_claude_review"
        )
        with self.assertRaises(ValueError):
            self.packet()

    def test_authorization(self):
        with self.assertRaises(ValueError):
            self.bridge.prepare(
                self.root, self.manifest, self.report, now=100, authorized=False
            )

    def test_receipt_is_not_release(self):
        r = self.accept(self.prepare())
        self.assertEqual(r["status"], "signed_review_pass")
        self.assertFalse(r["claude_execution_verified"])
        self.assertFalse(r["production_ready"])

    def test_report_changed_after_prepare(self):
        p = self.prepare()
        self.report["environment"] = {"python": "changed"}
        with self.assertRaises(ValueError):
            self.accept(p)

    def test_replay(self):
        p = self.prepare()
        self.accept(p)
        with self.assertRaises(ValueError):
            self.accept(p)

    def test_scope_missing(self):
        c = a.Controller(replace(self.audit.config, scopes=("regression",)))
        with self.assertRaises(ValueError):
            h.Handoff(self.cfg, c)

    def test_handoff_no_token_in_packet(self):
        p = self.prepare()
        self.assertNotIn("approval_token", p["packet"])
        self.assertEqual(
            p["request"]["candidate_sha256"], p["packet"]["candidate_sha256"]
        )
