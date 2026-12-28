import json
import tempfile
import unittest
from pathlib import Path

from scripts import v2_ext_dependencies as d


class DependencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "repo"
        self.root.mkdir()
        self.snapshot = self.root.parent / "osv.json"

    def put(self, path, value):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value if isinstance(value, str) else json.dumps(value))
        return p

    def advisory(self, name="demo", ecosystem="PyPI", **kwargs):
        return {
            "id": "TEST-001",
            "affected": [{"package": {"name": name, "ecosystem": ecosystem}, **kwargs}],
        }

    def scan(self, records=None):
        if records is not None:
            self.snapshot.write_text(
                json.dumps(
                    {
                        "source": "fixture",
                        "retrieved_at": "2026-12-15T00:00:00Z",
                        "records": records,
                    }
                )
            )
        return d.scan(self.root, self.snapshot if records is not None else None)

    def test_pin_and_constraints(self):
        self.put("requirements.txt", "Demo_Pkg==1.2.0\nother>=1\n")
        rows = self.scan()["dependencies"]
        self.assertEqual(
            [(r["name"], r["version"]) for r in rows],
            [("demo-pkg", "1.2.0"), ("other", None)],
        )
        self.assertEqual(rows[0]["status"], "not_evaluated")
        self.assertEqual(rows[1]["status"], "unresolved_version")

    def test_markers_and_hashes(self):
        self.put(
            "requirements.txt",
            'demo==1.0; python_version < "3.12"\nother==2.0 \\\n --hash=sha256:abcd\n',
        )
        rows = self.scan()["dependencies"]
        self.assertTrue(rows[0]["conditional"])
        self.assertEqual(rows[1]["version"], "2.0")

    def test_secret_and_includes(self):
        self.put(
            "requirements.txt",
            "--index-url https://user:SECRET@example.com\n-r absent.txt\ndemo @ https://user:SECRET@example.com/x\n",
        )
        report = self.scan()
        self.assertNotIn("SECRET", json.dumps(report))
        self.assertFalse(report["inventory_complete_for_supported_formats"])
        self.assertIsNone(report["dependencies"][0]["version"])

    def test_pyproject(self):
        self.put(
            "pyproject.toml",
            '[project]\ndependencies=["demo==1.0"]\n[project.optional-dependencies]\ntest=["pytest>=7"]\n[build-system]\nrequires=["setuptools>=60"]\n[dependency-groups]\ndev=["ruff==1.0"]\n',
        )
        self.assertEqual(
            {r["name"] for r in self.scan()["dependencies"]},
            {"demo", "pytest", "setuptools", "ruff"},
        )

    def test_lock_transitive(self):
        self.put(
            "package-lock.json",
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "root"},
                    "node_modules/a": {"version": "1.0.0"},
                    "node_modules/a/node_modules/@scope/b": {"version": "2.0.0"},
                },
            },
        )
        rows = self.scan()["dependencies"]
        self.assertEqual({r["name"] for r in rows}, {"a", "@scope/b"})
        self.assertTrue(all(r["evidence"] == "lockfile" for r in rows))

    def test_npm_alias_local(self):
        self.put(
            "package-lock.json",
            {
                "lockfileVersion": 3,
                "packages": {
                    "node_modules/a": {"name": "real", "version": "1.0.0"},
                    "node_modules/b": {"link": True, "resolved": "../secret"},
                },
            },
        )
        rows = self.scan()["dependencies"]
        self.assertEqual(
            {(r["name"], r["version"]) for r in rows}, {("real", "1.0.0"), ("b", None)}
        )

    def test_npm_manifest(self):
        self.put(
            "package.json",
            {
                "dependencies": {"a": "^1.0.0", "b": "2.0.0", "c": "npm:real@1.0.0"},
                "peerDependencies": {"d": "*"},
            },
        )
        self.assertEqual(
            {r["name"]: r["version"] for r in self.scan()["dependencies"]},
            {"a": None, "b": "2.0.0", "c": None, "d": None},
        )

    def test_explicit_version(self):
        self.put("requirements.txt", "demo==1.0.0\n")
        r = self.scan([self.advisory(versions=["1.0"])])
        self.assertEqual(r["dependencies"][0]["status"], "affected_in_snapshot")
        self.assertEqual(r["findings"][0]["advisory_id"], "TEST-001")
        self.assertFalse(r["snapshot"]["authenticity_verified"])

    def test_pypi_boundaries(self):
        self.put("requirements.txt", "demo==2.0\n")
        adv = self.advisory(
            ranges=[
                {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.0"}]}
            ]
        )
        self.assertEqual(
            self.scan([adv])["dependencies"][0]["status"], "no_match_in_snapshot"
        )
        self.put("requirements.txt", "demo==1.9\n")
        self.assertEqual(
            self.scan([adv])["dependencies"][0]["status"], "affected_in_snapshot"
        )

    def test_npm_range(self):
        self.put("package.json", {"dependencies": {"demo": "1.9.0"}})
        adv = self.advisory(
            ecosystem="npm",
            ranges=[
                {
                    "type": "SEMVER",
                    "events": [{"introduced": "1.0.0"}, {"last_affected": "1.9.0"}],
                }
            ],
        )
        self.assertEqual(
            self.scan([adv])["dependencies"][0]["status"], "affected_in_snapshot"
        )

    def test_unsupported_range_not_clean(self):
        self.put("requirements.txt", "demo==1.0\n")
        adv = self.advisory(ranges=[{"type": "GIT", "events": [{"introduced": "0"}]}])
        self.assertEqual(self.scan([adv])["dependencies"][0]["status"], "inconclusive")

    def test_withdrawn(self):
        self.put("requirements.txt", "demo==1.0\n")
        adv = self.advisory(versions=["1.0"])
        adv["withdrawn"] = "2026-01-01T00:00:00Z"
        self.assertEqual(
            self.scan([adv])["dependencies"][0]["status"], "no_match_in_snapshot"
        )

    def test_missing_snapshot_and_empty_snapshot_distinct(self):
        self.put("requirements.txt", "demo==1.0\n")
        self.assertEqual(self.scan()["dependencies"][0]["status"], "not_evaluated")
        self.assertEqual(
            self.scan([])["dependencies"][0]["status"], "no_match_in_snapshot"
        )

    def test_invalid_snapshot(self):
        self.put("requirements.txt", "demo==1.0\n")
        with self.assertRaises(ValueError):
            self.scan([{"id": "bad", "affected": None}])

    def test_symlink_and_unsupported_lock(self):
        outside = self.root.parent / "private"
        outside.write_text("secret==1.0")
        (self.root / "requirements.txt").symlink_to(outside)
        self.put("uv.lock", "ignored")
        r = self.scan()
        self.assertFalse(r["dependencies"])
        self.assertFalse(r["inventory_complete_for_supported_formats"])

    def test_no_claim_complete(self):
        self.put("requirements.txt", "demo==1.0\n")
        r = self.scan([])
        self.assertFalse(r["security_qualification_complete"])
        self.assertFalse(r["installed_environment_verified"])

    def test_fixed_boundary_not_upgrade_approval(self):
        self.put("requirements.txt", "demo==1.0\n")
        adv = self.advisory(
            ranges=[
                {"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "2.0"}]}
            ]
        )
        f = self.scan([adv])["findings"][0]
        self.assertEqual(f["fixed_boundaries_to_review"], ["2.0"])
        self.assertFalse(f["upgrade_validated"])

    def test_malformed_range_not_clean(self):
        self.put("requirements.txt", "demo==1.0\n")
        for events in (
            [{"fixed": "2.0"}],
            [{"introduced": "0"}, {"limit": "2.0"}],
            [{"introduced": "2.0"}, {"fixed": "1.0"}],
        ):
            with self.subTest(events=events):
                adv = self.advisory(ranges=[{"type": "ECOSYSTEM", "events": events}])
                self.assertEqual(
                    self.scan([adv])["dependencies"][0]["status"], "inconclusive"
                )

    def test_multiple_intervals(self):
        self.put("requirements.txt", "demo==2.5\n")
        adv = self.advisory(
            ranges=[
                {
                    "type": "ECOSYSTEM",
                    "events": [
                        {"introduced": "0"},
                        {"fixed": "2.0"},
                        {"introduced": "3.0"},
                        {"fixed": "4.0"},
                    ],
                }
            ]
        )
        self.assertEqual(
            self.scan([adv])["dependencies"][0]["status"], "no_match_in_snapshot"
        )

    def test_nonstandard_registry_not_assumed(self):
        self.put(
            "package-lock.json",
            {
                "lockfileVersion": 3,
                "packages": {
                    "node_modules/demo": {
                        "version": "1.0.0",
                        "resolved": "https://private.example/demo.tgz",
                    }
                },
            },
        )
        self.assertIsNone(self.scan()["dependencies"][0]["version"])

    def test_npm_prerelease_not_assumed(self):
        self.put("package.json", {"dependencies": {"demo": "1.0.0-beta.1"}})
        self.assertEqual(
            self.scan([])["dependencies"][0]["status"], "unresolved_version"
        )

    def test_duplicate_advisory_rejected(self):
        adv = self.advisory(versions=["1.0"])
        with self.assertRaises(ValueError):
            self.scan([adv, adv])


if __name__ == "__main__":
    unittest.main()
