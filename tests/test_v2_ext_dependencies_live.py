import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import v2_ext_dependencies_live as live


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "requirements.txt").write_text(
            "demo==1.0\nprivate-package==2.0\ndemo>=1\n"
        )
        self.cfg = dict(enabled=True, allow_network=True, public_packages=["PyPI:demo"])

    def run_scan(self, replies, **kw):
        transport = Mock(side_effect=replies)
        result = live.scan(
            self.root, live.Config.from_mapping(self.cfg | kw), transport=transport
        )
        return result, transport

    def test_disabled(self):
        with patch.object(live.inventory, "scan", side_effect=AssertionError):
            self.assertEqual(live.scan(self.root, live.Config())["status"], "disabled")

    def test_explicit_network_consent(self):
        result, t = self.run_scan([], allow_network=False)
        t.assert_not_called()
        self.assertEqual(result["status"], "network_not_authorized")

    def test_bad_config(self):
        for bad in [
            {"enabled": 1},
            {"timeout_seconds": 0},
            {"max_requests": True},
            {"max_pages": 0},
            {"unknown": 1},
            {"public_packages": ["npm:.."]},
            {"public_packages": "PyPI:demo"},
            {"osv_enabled": "true"},
            {"max_response_bytes": 1},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                live.Config.from_mapping(bad)

    def test_allowlist_and_unresolved(self):
        result, t = self.run_scan([{}], registry_enabled=False)
        self.assertEqual(t.call_count, 1)
        self.assertEqual(result["results"][0]["osv"]["status"], "no_match_returned")
        self.assertEqual(result["results"][1]["osv"]["status"], "not_allowlisted")
        self.assertEqual(result["unresolved_rows"], 1)
        self.assertFalse(result["security_qualification_complete"])
        self.assertEqual(result["provenance"], "injected_transport")
        self.assertNotIn("private-package", str(t.call_args_list))

    def test_dedup(self):
        (self.root / "requirements-extra.txt").write_text("demo==1.0\n")
        r, t = self.run_scan([{}], registry_enabled=False)
        self.assertEqual(t.call_count, 1)
        self.assertEqual(r["results"][0]["manifest_rows"], 2)

    def test_osv_pages(self):
        r, t = self.run_scan(
            [
                {"vulns": [{"id": "OSV-1"}], "next_page_token": "abc"},
                {"vulns": [{"id": "OSV-2"}]},
            ],
            registry_enabled=False,
        )
        self.assertEqual(r["results"][0]["osv"]["advisory_ids"], ["OSV-1", "OSV-2"])
        self.assertEqual(t.call_args_list[1].args[1]["page_token"], "abc")

    def test_page_limit_partial_positive(self):
        r, _ = self.run_scan(
            [{"vulns": [{"id": "OSV-1"}], "next_page_token": "abc"}],
            registry_enabled=False,
            max_pages=1,
        )
        o = r["results"][0]["osv"]
        self.assertEqual(o["status"], "partial")
        self.assertEqual(o["advisory_ids"], ["OSV-1"])

    def test_repeated_token(self):
        r, t = self.run_scan(
            [{"next_page_token": "a"}, {"next_page_token": "a"}], registry_enabled=False
        )
        self.assertEqual(t.call_count, 2)
        self.assertEqual(r["results"][0]["osv"]["status"], "partial")

    def test_malformed(self):
        for reply in [
            {"error": "secret"},
            {"vulns": None},
            {"vulns": [{"id": "bad id"}]},
            {"next_page_token": 1},
        ]:
            r, _ = self.run_scan([reply], registry_enabled=False)
            self.assertEqual(r["results"][0]["osv"]["status"], "partial")
            self.assertNotIn("secret", json.dumps(r))

    def test_network_failure_no_secret(self):
        r, _ = self.run_scan([TimeoutError("secret token")], registry_enabled=False)
        self.assertEqual(r["results"][0]["osv"]["status"], "partial")
        self.assertNotIn("secret token", json.dumps(r))

    def test_budget(self):
        r, t = self.run_scan([{}], max_requests=1)
        self.assertEqual(t.call_count, 1)
        self.assertEqual(r["results"][0]["registry"]["status"], "unavailable")
        self.assertEqual(r["requests_attempted"], 1)

    def test_pypi_newer(self):
        r, t = self.run_scan(
            [
                {},
                {
                    "info": {"name": "Demo", "version": "2.0"},
                    "urls": [{"yanked": False}],
                },
            ]
        )
        self.assertEqual(r["results"][0]["registry"]["status"], "newer_reported")
        self.assertEqual(t.call_args_list[1].args[0], "https://pypi.org/pypi/demo/json")

    def test_pypi_yanked_or_prerelease(self):
        for version, yanked in [("2.0", True), ("2.0rc1", False)]:
            r, _ = self.run_scan(
                [
                    {
                        "info": {"name": "demo", "version": version},
                        "urls": [{"yanked": yanked}],
                    }
                ],
                osv_enabled=False,
            )
            self.assertEqual(r["results"][0]["registry"]["status"], "unavailable")

    def test_registry_identity(self):
        r, _ = self.run_scan(
            [
                {
                    "info": {"name": "other", "version": "9.0"},
                    "urls": [{"yanked": False}],
                }
            ],
            osv_enabled=False,
        )
        self.assertEqual(r["results"][0]["registry"]["status"], "unavailable")

    def test_npm_scoped(self):
        (self.root / "package.json").write_text(
            json.dumps({"dependencies": {"@scope/demo": "1.0.0"}})
        )
        r, t = self.run_scan(
            [{"name": "@scope/demo", "version": "2.0.0"}],
            public_packages=["npm:@scope/demo"],
            osv_enabled=False,
        )
        self.assertEqual(
            t.call_args.args[0], "https://registry.npmjs.org/%40scope%2Fdemo/latest"
        )
        self.assertEqual(
            next(x for x in r["results"] if x["ecosystem"] == "npm")["registry"][
                "status"
            ],
            "newer_reported",
        )

    def test_no_sources(self):
        r, t = self.run_scan([], osv_enabled=False, registry_enabled=False)
        t.assert_not_called()
        self.assertEqual(r["status"], "no_sources_enabled")

    def test_transport_blocks_other_hosts(self):
        with self.assertRaises(ValueError):
            live.http_json("https://example.org/", None, 2, 1024)

    def test_transport_reject_redirect(self):
        self.assertIsNone(
            live.NoRedirect().redirect_request(
                None, None, 302, "", {}, "https://other.example"
            )
        )

    def test_transport_bounds(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b" " * 1025
        with patch.object(live, "build_opener") as builder:
            builder.return_value.open.return_value = response
            with self.assertRaises(ValueError):
                live.http_json("https://api.osv.dev/v1/query", {}, 2, 1024)
            response.read.assert_called_once_with(1025)

    def test_registry_dedup_versions(self):
        (self.root / "requirements-extra.txt").write_text("demo==2.0\n")
        r, t = self.run_scan(
            [{"info": {"name": "demo", "version": "2.0"}, "urls": [{"yanked": False}]}],
            osv_enabled=False,
        )
        self.assertEqual(t.call_count, 1)
        self.assertEqual(
            [x["registry"]["status"] for x in r["results"][:2]],
            ["newer_reported", "same_reported"],
        )

    def test_http_request_and_duplicate_json(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.side_effect = [b'{"vulns":[]}', b'{"vulns":[],"vulns":[]}']
        with patch.object(live, "build_opener") as builder:
            builder.return_value.open.return_value = response
            payload = {
                "package": {"ecosystem": "PyPI", "name": "demo"},
                "version": "1.0",
            }
            self.assertEqual(live.http_json(live.OSV, payload, 3, 1024), {"vulns": []})
            request = builder.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(json.loads(request.data), payload)
            self.assertEqual(builder.return_value.open.call_args.kwargs["timeout"], 3)
            self.assertEqual(builder.call_args.args[0].proxies, {})
            with self.assertRaises(ValueError):
                live.http_json(live.OSV, payload, 3, 1024)

    def test_withdrawn_advisory(self):
        r, _ = self.run_scan(
            [{"vulns": [{"id": "TEST-1", "withdrawn": "2026-01-01T00:00:00Z"}]}],
            registry_enabled=False,
        )
        self.assertEqual(r["results"][0]["osv"]["status"], "partial")
        self.assertEqual(r["results"][0]["osv"]["advisory_ids"], [])

    def test_no_match_does_not_prove_security(self):
        (self.root / "requirements.txt").write_text("demo==1.0\n")
        r, _ = self.run_scan([{}], registry_enabled=False)
        self.assertTrue(r["query_coverage_complete"])
        self.assertFalse(r["security_qualification_complete"])
        self.assertFalse(r["installed_environment_verified"])
