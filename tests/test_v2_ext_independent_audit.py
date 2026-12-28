import unittest
from dataclasses import replace

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from scripts import v2_ext_independent_audit as a

SHA = "a" * 64
EVIDENCE = {"diff": "b" * 64, "tests": "c" * 64}


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.key = Ed25519PrivateKey.generate()
        self.cfg = a.Config(
            enabled=True,
            reviewer_id="external-reviewer",
            model="claude-review",
            public_key_hex=self.key.public_key()
            .public_bytes(Encoding.Raw, PublicFormat.Raw)
            .hex(),
            scopes=("regression", "live-contracts"),
        )
        self.control = a.Controller(self.cfg)

    def prepare(self):
        return self.control.prepare(candidate_sha256=SHA, evidence=EVIDENCE, now=100)

    def response(self, req, **changes):
        report = dict(
            schema="v3-audit-report/1",
            request_sha256=a.digest(req),
            reviewer_id=self.cfg.reviewer_id,
            model=self.cfg.model,
            completed_at=101,
            checks={s: "pass" for s in self.cfg.scopes},
            findings=[],
        )
        report.update(changes)
        return report, self.key.sign(a.canonical(report)).hex()

    def accept(self, req, **changes):
        report, sig = self.response(req, **changes)
        return self.control.accept(
            report, sig, candidate_sha256=SHA, evidence=EVIDENCE, now=102
        )

    def test_disabled(self):
        c = a.Controller(a.Config())
        self.assertRaises(
            ValueError, c.prepare, candidate_sha256=SHA, evidence=EVIDENCE, now=100
        )

    def test_signed_pass_never_releases(self):
        out = self.accept(self.prepare()["request"])
        self.assertEqual(out["status"], "signed_review_pass")
        self.assertFalse(out["production_ready"])
        self.assertFalse(out["claude_execution_verified"])
        self.assertFalse(out["independence_proven"])

    def test_missing_scope(self):
        req = self.prepare()["request"]
        with self.assertRaises(ValueError):
            self.accept(req, checks={"regression": "pass"})

    def test_finding_blocks(self):
        req = self.prepare()["request"]
        out = self.accept(
            req,
            findings=[
                {
                    "id": "F1",
                    "severity": "high",
                    "evidence": ["diff"],
                    "summary": "unresolved defect",
                }
            ],
        )
        self.assertEqual(out["status"], "review_blocked")

    def test_not_run_blocks(self):
        req = self.prepare()["request"]
        out = self.accept(
            req, checks={"regression": "pass", "live-contracts": "not_run"}
        )
        self.assertEqual(out["status"], "review_blocked")

    def test_replay(self):
        req = self.prepare()["request"]
        self.accept(req)
        with self.assertRaises(ValueError):
            self.accept(req)

    def test_wrong_candidate(self):
        req = self.prepare()["request"]
        report, sig = self.response(req)
        with self.assertRaises(ValueError):
            self.control.accept(
                report, sig, candidate_sha256="d" * 64, evidence=EVIDENCE, now=102
            )

    def test_wrong_signer(self):
        req = self.prepare()["request"]
        report, _ = self.response(req)
        sig = Ed25519PrivateKey.generate().sign(a.canonical(report)).hex()
        with self.assertRaises(ValueError):
            self.control.accept(
                report, sig, candidate_sha256=SHA, evidence=EVIDENCE, now=102
            )

    def test_dispatch_denied_default(self):
        p = self.prepare()
        with self.assertRaises(ValueError):
            self.control.dispatch(
                p["approval_token"],
                lambda x: self.fail("unexpected dispatch"),
                candidate_sha256=SHA,
                evidence=EVIDENCE,
                now=101,
            )

    def test_config_invalid(self):
        for opts in (
            {"enabled": 1},
            {"ttl_seconds": 0},
            {"scopes": ("a", "a")},
            {"public_key_hex": "bad"},
            {"allow_dispatch": True},
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                a.Config(**opts)

    def test_dispatch_once(self):
        self.control = a.Controller(replace(self.cfg, allow_dispatch=True))
        p = self.prepare()
        seen = []

        def send(req):
            seen.append(req)
            return "receipt-pending"

        ctx = dict(candidate_sha256=SHA, evidence=EVIDENCE, now=101)
        self.assertEqual(
            self.control.dispatch(p["approval_token"], send, **ctx), "receipt-pending"
        )
        self.assertEqual(seen, [p["request"]])
        with self.assertRaises(ValueError):
            self.control.dispatch(p["approval_token"], send, **ctx)
        self.assertEqual(len(seen), 1)
        self.accept(p["request"])

    def test_dispatch_uncertain_no_retry(self):
        self.control = a.Controller(replace(self.cfg, allow_dispatch=True))
        p = self.prepare()
        ctx = dict(candidate_sha256=SHA, evidence=EVIDENCE, now=101)

        def send(req):
            raise TimeoutError("unknown delivery")

        with self.assertRaises(TimeoutError):
            self.control.dispatch(p["approval_token"], send, **ctx)
        with self.assertRaises(ValueError):
            self.control.dispatch(p["approval_token"], send, **ctx)

    def test_wrong_token(self):
        self.control = a.Controller(replace(self.cfg, allow_dispatch=True))
        self.prepare()
        with self.assertRaises(ValueError):
            self.control.dispatch(
                "wrong",
                lambda x: self.fail("unexpected dispatch"),
                candidate_sha256=SHA,
                evidence=EVIDENCE,
                now=101,
            )

    def test_expiry(self):
        self.control = a.Controller(replace(self.cfg, ttl_seconds=2))
        req = self.prepare()["request"]
        report, sig = self.response(req)
        with self.assertRaises(ValueError):
            self.control.accept(
                report, sig, candidate_sha256=SHA, evidence=EVIDENCE, now=102
            )

    def test_changed_evidence(self):
        req = self.prepare()["request"]
        report, sig = self.response(req)
        with self.assertRaises(ValueError):
            self.control.accept(
                report, sig, candidate_sha256=SHA, evidence={"diff": "d" * 64}, now=102
            )

    def test_tampered_report(self):
        req = self.prepare()["request"]
        report, sig = self.response(req)
        report["checks"]["regression"] = "fail"
        with self.assertRaises(ValueError):
            self.control.accept(
                report, sig, candidate_sha256=SHA, evidence=EVIDENCE, now=102
            )

    def test_superseded_request(self):
        req = self.prepare()["request"]
        self.prepare()
        with self.assertRaises(ValueError):
            self.accept(req)

    def test_cancel_and_restart(self):
        req = self.prepare()["request"]
        self.control.cancel()
        with self.assertRaises(ValueError):
            self.accept(req)
        req = self.prepare()["request"]
        self.control = a.Controller(self.cfg)
        with self.assertRaises(ValueError):
            self.accept(req)

    def test_external_evidence_rejected(self):
        req = self.prepare()["request"]
        with self.assertRaises(ValueError):
            self.accept(
                req,
                findings=[
                    {
                        "id": "F1",
                        "severity": "info",
                        "evidence": ["unknown"],
                        "summary": "bad reference",
                    }
                ],
            )

    def test_config_mapping_and_bounds(self):
        self.assertEqual(a.Config.from_mapping({"scopes": ["one"]}).scopes, ("one",))
        with self.assertRaises(ValueError):
            a.Config.from_mapping({"unexpected": True})
        with self.assertRaises(ValueError):
            self.control.prepare(
                candidate_sha256=SHA, evidence={"private": "not-a-hash"}, now=100
            )

    def test_request_snapshot_not_mutable(self):
        req = self.prepare()["request"]
        req["evidence"]["diff"] = "d" * 64
        with self.assertRaises(ValueError):
            self.accept(req)

    def test_report_size_limit(self):
        self.control = a.Controller(replace(self.cfg, max_report_bytes=1024))
        req = self.prepare()["request"]
        with self.assertRaises(ValueError):
            self.accept(
                req,
                findings=[
                    {
                        "id": "F1",
                        "severity": "info",
                        "evidence": ["diff"],
                        "summary": "x" * 2000,
                    }
                ],
            )
