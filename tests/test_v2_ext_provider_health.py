import hashlib
import unittest

from scripts import v2_ext_performance as p
from scripts import v2_ext_provider_health as h
from scripts import v2_ext_selection as s

A, B, C = p.MODELS
NOW = 1800000000


def doc(spec=None, source="local_observed"):
    if spec is None:
        spec = [(A, "failure", 5), (B, "success", 5)]
    rows = []
    for model, outcome, count in spec:
        for _ in range(count):
            pin = hashlib.sha256(str(len(rows)).encode()).hexdigest()
            rows.append(
                dict(
                    event_sha256=pin,
                    evidence_sha256=pin,
                    model=model,
                    source=source,
                    observed_at=NOW,
                    outcome=outcome,
                    duration_ms=50,
                    cost_usd_micros=1,
                )
            )
    return {"schema": "v3-performance-events/1", "events": rows}


def quotas():
    return {m: {"as_of": NOW, "remaining_requests": 10} for m in p.MODELS}


def config(**kw):
    return h.Config.from_mapping({"enabled": True, "min_evaluated": 5, **kw})


def selector(**kw):
    return s.Config.from_mapping(
        {"enabled": True, "min_evaluated": 5, "min_successes_for_latency": 5, **kw}
    )


class HealthTests(unittest.TestCase):
    def args(self, **kw):
        return (
            dict(
                active_model=A,
                revision="rev1",
                last_switch_at=None,
                coverage_complete=True,
                document=doc(),
                quotas=quotas(),
                now=NOW,
                **{},
            )
            | kw
        )

    def test_disabled_no_input(self):
        r = h.preview(
            h.Config(), selector(), **self.args(document=object(), quotas=object())
        )
        self.assertEqual(r["status"], "disabled")
        self.assertFalse(r["launch_authorized"])

    def test_invalid_config(self):
        for bad in (
            {"enabled": 1},
            {"window_seconds": 0},
            {"max_age_seconds": 301, "window_seconds": 300},
            {"min_evaluated": 0},
            {"failure_threshold_bps": 0},
            {"healthy_max_failure_bps": 5000, "failure_threshold_bps": 4000},
            {"source": "operator_declared"},
            {"cooldown_seconds": -1},
            {"approval_ttl_seconds": False},
            {"typo": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                h.Config.from_mapping(bad)

    def test_unhealthy_to_healthy(self):
        r = h.preview(config(), selector(), **self.args())
        self.assertEqual(r["status"], "approval_required")
        self.assertEqual(r["active_model"], A)
        self.assertEqual(r["recommended_model"], B)
        self.assertEqual(r["health"][A]["state"], "unhealthy")
        self.assertEqual(r["health"][B]["state"], "healthy")
        self.assertFalse(r["launch_authorized"])
        self.assertFalse(r["provider_independently_verified"])

    def test_healthy_stays(self):
        r = h.preview(
            config(),
            selector(),
            **self.args(document=doc([(A, "success", 5), (B, "success", 5)])),
        )
        self.assertEqual(r["status"], "keep")
        self.assertIsNone(r["recommended_model"])

    def test_degraded_no_switch(self):
        d = doc([(A, "success", 4), (A, "failure", 1), (B, "success", 5)])
        r = h.preview(config(), selector(), **self.args(document=d))
        self.assertEqual(r["health"][A]["state"], "degraded")
        self.assertEqual(r["status"], "keep")

    def test_unknown_active_no_switch(self):
        for d in (
            doc([(A, "failure", 4), (B, "success", 5)]),
            doc([(A, "cancelled", 5), (B, "success", 5)]),
        ):
            r = h.preview(config(), selector(), **self.args(document=d))
            self.assertEqual(r["status"], "active_unknown")

    def test_freshness_and_window(self):
        d = doc()
        for e in d["events"][:5]:
            e["observed_at"] -= 301
        r = h.preview(config(), selector(), **self.args(document=d))
        self.assertEqual(r["health"][A]["state"], "unknown")
        for e in d["events"][:5]:
            e["observed_at"] -= 3600
        r = h.preview(config(), selector(), **self.args(document=d))
        self.assertEqual(r["health"][A]["evaluated"], 0)

    def test_incomplete_coverage(self):
        r = h.preview(config(), selector(), **self.args(coverage_complete=False))
        self.assertEqual(r["status"], "coverage_incomplete")
        self.assertIsNone(r["recommended_model"])

    def test_synthetic_never_approval(self):
        r = h.preview(
            config(source="synthetic"),
            selector(source="synthetic"),
            **self.args(document=doc(source="synthetic")),
        )
        self.assertEqual(r["status"], "simulation")
        self.assertFalse(r["approval_required"])

    def test_declared_cannot_trigger(self):
        r = h.preview(
            config(), selector(), **self.args(document=doc(source="operator_declared"))
        )
        self.assertEqual(r["status"], "active_unknown")

    def test_quota_and_selection_rules(self):
        q = quotas()
        q[B]["remaining_requests"] = 0
        r = h.preview(config(), selector(), **self.args(quotas=q))
        self.assertEqual(r["status"], "no_eligible_candidate")
        r = h.preview(config(), selector(max_p95_ms=10), **self.args())
        self.assertEqual(r["status"], "no_eligible_candidate")

    def test_selection_disabled_or_quota_bypass(self):
        for sel in (
            s.Config(),
            selector(require_quota=False),
            selector(source="synthetic"),
        ):
            r = h.preview(config(), sel, **self.args())
            self.assertEqual(r["status"], "selection_unavailable")

    def test_cooldown(self):
        r = h.preview(config(), selector(), **self.args(last_switch_at=NOW - 1))
        self.assertEqual(r["status"], "cooldown")
        r = h.preview(
            config(cooldown_seconds=0), selector(), **self.args(last_switch_at=NOW - 1)
        )
        self.assertEqual(r["status"], "approval_required")

    def test_duplicate_or_future_invalid(self):
        d = doc()
        d["events"].append(d["events"][0])
        with self.assertRaises(ValueError):
            h.preview(config(), selector(), **self.args(document=d))
        d = doc()
        d["events"][0]["observed_at"] += 1
        with self.assertRaises(ValueError):
            h.preview(config(), selector(), **self.args(document=d))

    def test_pending_once(self):
        ctl = h.Controller(config(), selector())
        r = ctl.request(**self.args())
        intent = ctl.confirm(r["approval_token"], **self.args(now=NOW + 1))
        self.assertEqual(intent["selected_model"], B)
        self.assertEqual(intent["expected_revision"], "rev1")
        self.assertFalse(intent["launch_authorized"])
        with self.assertRaises(ValueError):
            ctl.confirm(r["approval_token"], **self.args())

    def test_revalidate_state(self):
        for change in (
            {"revision": "rev2"},
            {"coverage_complete": False},
            {"active_model": B},
            {"quotas": {}},
            {"document": doc([(A, "success", 5), (B, "success", 5)])},
            {"now": NOW + 120},
        ):
            ctl = h.Controller(config(), selector())
            r = ctl.request(**self.args())
            with self.subTest(change=change), self.assertRaises(ValueError):
                ctl.confirm(r["approval_token"], **self.args(**change))

    def test_wrong_token_and_cancel(self):
        ctl = h.Controller(config(), selector())
        r = ctl.request(**self.args())
        with self.assertRaises(ValueError):
            ctl.confirm("wrong", **self.args())
        ctl.cancel()
        with self.assertRaises(ValueError):
            ctl.confirm(r["approval_token"], **self.args())

    def test_new_request_invalidates_old(self):
        ctl = h.Controller(config(), selector())
        r = ctl.request(**self.args())
        r2 = ctl.request(**self.args())
        self.assertNotEqual(r["approval_token"], r2["approval_token"])
        with self.assertRaises(ValueError):
            ctl.confirm(r["approval_token"], **self.args())
        self.assertEqual(
            ctl.confirm(r2["approval_token"], **self.args())["selected_model"], B
        )

    def test_no_token_on_simulation_or_disabled(self):
        for cfg, sel, args in [
            (h.Config(), selector(), self.args()),
            (
                config(source="synthetic"),
                selector(source="synthetic"),
                self.args(document=doc(source="synthetic")),
            ),
        ]:
            self.assertNotIn("approval_token", h.Controller(cfg, sel).request(**args))

    def test_time_reversal_and_bad_revision(self):
        ctl = h.Controller(config(), selector())
        r = ctl.request(**self.args())
        with self.assertRaises(ValueError):
            ctl.confirm(r["approval_token"], **self.args(now=NOW - 1))
        with self.assertRaises(ValueError):
            h.preview(config(), selector(), **self.args(revision=""))
        with self.assertRaises(ValueError):
            h.preview(config(), selector(), **self.args(last_switch_at=NOW + 1))


if __name__ == "__main__":
    unittest.main()
