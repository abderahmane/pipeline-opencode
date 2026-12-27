import hashlib
import unittest
from copy import deepcopy

from scripts import v2_ext_measurement as m
from scripts import v2_ext_performance as p
from scripts import v2_ext_selection as s

A, B, C = p.MODELS
NOW = 1_800_000_000


def events(specs=((A, 100, 20, 10), (B, 50, 20, 20)), source="local_observed"):
    rows = []
    for model, duration, count, cost in specs:
        for _ in range(count):
            pin = hashlib.sha256(str(len(rows)).encode()).hexdigest()
            rows.append(
                dict(
                    event_sha256=pin,
                    evidence_sha256=pin,
                    model=model,
                    source=source,
                    observed_at=NOW,
                    outcome="success",
                    duration_ms=duration,
                    cost_usd_micros=cost,
                )
            )
    return {"schema": "v3-performance-events/1", "events": rows}


def quotas():
    return {model: {"as_of": NOW, "remaining_requests": 5} for model in p.MODELS}


def cfg(**kw):
    return s.Config.from_mapping({"enabled": True, **kw})


def preview(config=None, document=None, quota=None, active=A, now=NOW):
    return s.preview(
        config or cfg(),
        active_model=active,
        document=events() if document is None else document,
        quotas=quotas() if quota is None else quota,
        now=now,
    )


class SelectionTests(unittest.TestCase):
    def test_disabled_preserves_one_active_without_reading_input(self):
        r = preview(s.Config(), document=object(), quota=object())
        self.assertEqual(r["active_model"], A)
        self.assertIsNone(r["recommended_model"])
        self.assertFalse(r["launch_authorized"])

    def test_config_invalid(self):
        for bad in (
            {"enabled": 1},
            {"bad": 1},
            {"models": []},
            {"models": [A, A]},
            {"models": ["unknown"]},
            {"min_evaluated": True},
            {"min_success_bps": 10001},
            {"priorities": ["latency", "latency"]},
            {"priorities": ["unknown"]},
            {"quota_max_age_seconds": 0},
            {"source": "operator_declared"},
            {"max_mean_cost_usd_micros": -1},
            {"approval_ttl_seconds": 0},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                s.Config.from_mapping(bad)

    def test_single_recommendation_no_mutation_or_launch(self):
        d, q = events(), quotas()
        old = deepcopy((d, q))
        r = preview(document=d, quota=q)
        self.assertEqual(r["recommended_model"], B)
        self.assertEqual(r["active_model"], A)
        self.assertTrue(r["approval_required"])
        self.assertFalse(r["launch_authorized"])
        self.assertEqual((d, q), old)

    def test_cost_priority_and_cap(self):
        self.assertEqual(
            preview(cfg(priorities=["cost", "success"]))["recommended_model"], A
        )
        self.assertEqual(
            preview(cfg(max_mean_cost_usd_micros=10))["recommended_model"], A
        )

    def test_unknown_cost_not_zero(self):
        d = events(((A, 100, 20, 10), (B, 50, 20, None)))
        self.assertEqual(preview(cfg(priorities=["cost"]), d)["recommended_model"], A)
        self.assertIn(
            "cost_unknown", preview(cfg(max_mean_cost_usd_micros=100), d)["excluded"][B]
        )

    def test_insufficient_samples_and_cancellations(self):
        d = events(((A, 100, 20, 10), (B, 50, 20, 20)))
        d["events"][-1]["outcome"] = "cancelled"
        self.assertIn("insufficient_sample", preview(document=d)["excluded"][B])

    def test_failure_timeout_threshold(self):
        d = events()
        d["events"][-1]["outcome"] = "failure"
        d["events"][-2]["outcome"] = "timeout"
        self.assertIn(
            "success_below_threshold",
            preview(cfg(min_success_bps=9500), d)["excluded"][B],
        )

    def test_latency_limit(self):
        self.assertIn(
            "latency_above_threshold", preview(cfg(max_p95_ms=60))["excluded"][A]
        )

    def test_quota_missing_exhausted_stale_future(self):
        for entry, expected in [
            (None, "quota_unknown"),
            ({"as_of": NOW, "remaining_requests": 0}, "quota_exhausted"),
            ({"as_of": NOW - 301, "remaining_requests": 5}, "quota_stale"),
            ({"as_of": NOW + 1, "remaining_requests": 5}, "quota_stale"),
        ]:
            q = quotas()
            if entry is None:
                q.pop(B)
            else:
                q[B] = entry
            self.assertIn(expected, preview(quota=q)["excluded"][B])

    def test_quota_optional_explicitly(self):
        self.assertEqual(
            preview(cfg(require_quota=False), quota={})["recommended_model"], B
        )
        q = quotas()
        q[B]["remaining_requests"] = 0
        self.assertEqual(
            preview(cfg(require_quota=False), quota=q)["recommended_model"], A
        )

    def test_no_candidate_does_not_fallback_or_authorize(self):
        r = preview(quota={})
        self.assertIsNone(r["recommended_model"])
        self.assertEqual(r["active_model"], A)
        self.assertFalse(r["launch_authorized"])

    def test_tie_keeps_active_then_config_order(self):
        d = events(((A, 100, 20, 10), (B, 100, 20, 10)))
        self.assertEqual(preview(document=d, active=B)["recommended_model"], B)
        self.assertEqual(
            preview(cfg(models=[B, A]), d, active=C)["recommended_model"], B
        )

    def test_synthetic_isolation_and_no_approval(self):
        d = events(source="synthetic")
        self.assertIsNone(preview(document=d)["recommended_model"])
        config = cfg(source="synthetic")
        r = preview(config, d)
        self.assertTrue(r["simulation_only"])
        with self.assertRaises(ValueError):
            s.confirm(
                config,
                r,
                r["proposal_sha256"],
                active_model=A,
                document=d,
                quotas=quotas(),
                now=NOW,
            )

    def test_confirmation_only_one_model_no_dispatch(self):
        r = preview()
        result = s.confirm(
            cfg(),
            r,
            r["proposal_sha256"],
            active_model=A,
            document=events(),
            quotas=quotas(),
            now=NOW + 1,
        )
        self.assertEqual(result["selected_model"], B)
        self.assertFalse(result["launch_authorized"])
        self.assertTrue(result["requires_external_activation"])

    def test_confirmation_stale_changed_or_tampered(self):
        r = preview()
        for altered, token, q, config, now, active in [
            (r, "0" * 64, quotas(), cfg(), NOW, A),
            (
                {**r, "recommended_model": C},
                r["proposal_sha256"],
                quotas(),
                cfg(),
                NOW,
                A,
            ),
            (r, r["proposal_sha256"], {}, cfg(), NOW, A),
            (r, r["proposal_sha256"], quotas(), cfg(min_success_bps=8000), NOW, A),
            (r, r["proposal_sha256"], quotas(), cfg(), NOW + 121, A),
            (r, r["proposal_sha256"], quotas(), cfg(), NOW, C),
        ]:
            with self.subTest(now=now, active=active), self.assertRaises(ValueError):
                s.confirm(
                    config,
                    altered,
                    token,
                    active_model=active,
                    document=events(),
                    quotas=q,
                    now=now,
                )

    def test_new_measurement_invalidates_proposal(self):
        r = preview()
        d = events()
        d["events"].pop()
        with self.assertRaises(ValueError):
            s.confirm(
                cfg(),
                r,
                r["proposal_sha256"],
                active_model=A,
                document=d,
                quotas=quotas(),
                now=NOW,
            )

    def test_old_data_not_eligible(self):
        d = events()
        for event in d["events"]:
            event["observed_at"] -= 8 * p.DAY
        self.assertIsNone(preview(document=d)["recommended_model"])

    def test_duplicate_event_rejected(self):
        d = events()
        d["events"].append(d["events"][0])
        with self.assertRaises(ValueError):
            preview(document=d)

    def test_measurement_integration(self):
        c = m.Collector(
            m.Config(enabled=True, source="local_observed"), wall_time=lambda: NOW
        )
        for _ in range(20):
            c.observe(B, lambda: 1)
        self.assertEqual(preview(document=c.document())["recommended_model"], B)

    def test_invalid_quota_and_active(self):
        for q in ({B: {"as_of": NOW, "remaining_requests": True}}, {"unknown": {}}, []):
            with self.assertRaises(ValueError):
                preview(quota=q)
        with self.assertRaises(ValueError):
            preview(active="unknown")

    def test_quota_expiry_during_approval(self):
        q = quotas()
        q[B]["as_of"] = NOW - 299
        r = preview(quota=q)
        with self.assertRaises(ValueError):
            s.confirm(
                cfg(),
                r,
                r["proposal_sha256"],
                active_model=A,
                document=events(),
                quotas=q,
                now=NOW + 2,
            )

    def test_quota_priority_and_minimum(self):
        q = quotas()
        q[A]["remaining_requests"] = 9
        self.assertEqual(
            preview(cfg(priorities=["quota"]), quota=q)["recommended_model"], A
        )
        self.assertIn(
            "quota_exhausted",
            preview(cfg(min_remaining_requests=6), quota=q)["excluded"][B],
        )

    def test_latency_sample_separate_from_total(self):
        d = events(((A, 100, 21, 10), (B, 50, 20, 20)))
        d["events"][-1]["outcome"] = "failure"
        self.assertIn("latency_sample_insufficient", preview(document=d)["excluded"][B])
        self.assertEqual(
            preview(cfg(min_successes_for_latency=19, priorities=["latency"]), d)[
                "recommended_model"
            ],
            B,
        )

    def test_exact_success_threshold(self):
        d = events(((A, 100, 3, 10),))
        d["events"][-1]["outcome"] = "failure"
        r = preview(
            cfg(min_evaluated=3, priorities=["success"], min_success_bps=6667), d
        )
        self.assertIn("success_below_threshold", r["excluded"][A])

    def test_invalid_unicode_approval_and_expiry_boundary(self):
        r = preview()
        for token, now in [("é" * 64, NOW), (r["proposal_sha256"], NOW + 120)]:
            with self.assertRaises(ValueError):
                s.confirm(
                    cfg(),
                    r,
                    token,
                    active_model=A,
                    document=events(),
                    quotas=quotas(),
                    now=now,
                )

    def test_future_events_fail_closed(self):
        d = events()
        d["events"][0]["observed_at"] = NOW + 1
        with self.assertRaises(ValueError):
            preview(document=d)
