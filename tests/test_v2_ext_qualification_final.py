import hashlib
import tempfile
import unittest
from pathlib import Path

from scripts import v2_ext_qualification_final as q


class QualificationTests(unittest.TestCase):
    def test_disabled_default(self):
        self.assertEqual(
            q.run(Path("/nonexistent"), {}, q.Config())["status"], "disabled"
        )

    def test_invalid_config(self):
        for kwargs in (
            {"enabled": 1},
            {"test_timeout_seconds": 0},
            {"syntax_timeout_seconds": True},
            {"max_file_bytes": -1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                q.Config(**kwargs)

    def fixture(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name)
        (root / "a.py").write_text("x=1\n")
        return root, {"a.py": hashlib.sha256(b"x=1\n").hexdigest()}

    def test_integrity(self):
        root, expected = self.fixture()
        self.assertEqual(q.inventory(root, expected, 100), expected)

    def test_modified_refused(self):
        root, expected = self.fixture()
        (root / "a.py").write_text("x=2\n")
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 100)

    def test_extra_refused(self):
        root, expected = self.fixture()
        (root / "extra").write_text("")
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 100)

    def test_missing_refused(self):
        root, expected = self.fixture()
        (root / "a.py").unlink()
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 100)

    def test_symlink_refused(self):
        root, expected = self.fixture()
        (root / "a.py").unlink()
        (root / "a.py").symlink_to("/etc/passwd")
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 100)

    def test_bad_manifest_path(self):
        root, expected = self.fixture()
        expected["../a.py"] = expected["a.py"]
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 100)

    def test_size_limit(self):
        root, expected = self.fixture()
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 1)

    def test_exact_test_count(self):
        self.assertTrue(q.group_pass(0, (8, 0, 0), 8))
        for summary, code in [
            (None, 0),
            ((7, 0, 0), 0),
            ((8, 1, 0), 0),
            ((8, 0, 1), 0),
            ((8, 0, 0), 1),
        ]:
            self.assertFalse(q.group_pass(code, summary, 8))

    def test_release_always_blocked(self):
        r = q.result(True, True, True, [{"passed": True}], {})
        self.assertTrue(r["local_preflight_passed"])
        self.assertFalse(r["production_ready"])
        self.assertFalse(r["publication_authorized"])
        self.assertEqual(r["release_status"], "BLOCKED")

    def test_empty_groups_block(self):
        self.assertFalse(q.result(True, True, True, [], {})["local_preflight_passed"])

    def test_manifest_bad_digest(self):
        root, expected = self.fixture()
        expected["a.py"] = "not-sha"
        with self.assertRaises(ValueError):
            q.inventory(root, expected, 100)

    def test_audit_does_not_infer_full_configuration(self):
        r = q.configuration_audit(Path(__file__).resolve().parents[1])
        self.assertEqual(r["V2.15"]["status"], "partial")
        self.assertEqual(r["V2.20"]["status"], "explicit_schema_detected")
        self.assertEqual(r["V2.0–V2.14"]["status"], "unverified")

    def test_manifest_group_coverage(self):
        files = {"tests/test_a.py": "0" * 64, "tests/test_b.py": "1" * 64}
        q.validate_groups(
            files,
            [
                {"modules": ["test_a"], "expected": 1},
                {"modules": ["test_b"], "expected": 2},
            ],
        )
        for groups in (
            [{"modules": ["test_a"], "expected": 1}],
            [{"modules": ["test_a", "test_b", "test_b"], "expected": 3}],
            [{"modules": ["test_a", "test_b"], "expected": True}],
        ):
            with self.assertRaises(ValueError):
                q.validate_groups(files, groups)
