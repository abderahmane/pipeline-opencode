import asyncio
import hashlib
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

from scripts import v2_ext_measurement as m
from scripts import v2_ext_performance as dashboard

MODEL = dashboard.MODELS[0]
NOW = 1_800_000_000


def collector(**changes):
    config = m.Config.from_mapping({"enabled": True, **changes})
    ticks = iter([0, 123_456_789] * 100)
    return m.Collector(config, monotonic_ns=lambda: next(ticks), wall_time=lambda: NOW)


class MeasurementTests(unittest.TestCase):
    def test_default_disabled_no_instrumentation(self):
        clock = Mock(side_effect=AssertionError("clock invoked"))
        c = m.Collector(m.Config.from_mapping({}), monotonic_ns=clock)
        fn = Mock(return_value=object())
        self.assertIs(c.observe(MODEL, fn), fn.return_value)
        fn.assert_called_once_with()
        clock.assert_not_called()
        self.assertEqual(c.document()["events"], [])

    def test_config_validation(self):
        for invalid in (
            {"enabled": 1},
            {"unknown": 1},
            {"max_events": 0},
            {"max_events": 20001},
            {"max_duration_ms": True},
            {"max_duration_ms": 604800001},
            {"capture_cost": "true"},
            {"source": "operator_declared"},
            {"models": [MODEL, MODEL]},
            {"models": "all"},
            {"models": ["unrecognized"]},
            {"models": []},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                m.Config.from_mapping(invalid)
        with self.assertRaises(ValueError):
            m.Config(enabled="true")
        self.assertEqual(m.Config.from_mapping({"models": [MODEL]}).models, (MODEL,))

    def test_success_and_dashboard_contract(self):
        c = collector()
        marker = object()
        fn = Mock(return_value=marker)
        self.assertIs(c.observe(MODEL, fn), marker)
        fn.assert_called_once_with()
        (event,) = c.document()["events"]
        self.assertEqual(
            (event["duration_ms"], event["outcome"], event["source"]),
            (123, "success", "synthetic"),
        )
        self.assertIsNone(event["cost_usd_micros"])
        report = dashboard.summarize(c.document(), now=NOW)
        self.assertEqual(report["groups"][0]["current"]["success"], 1)
        self.assertFalse(report["provider_independently_verified"])

    def test_explicit_observed_source(self):
        c = collector(source="local_observed")
        c.observe(MODEL, lambda: "result")
        self.assertEqual(c.document()["events"][0]["source"], "local_observed")
        self.assertFalse(c.status()["provider_independently_verified"])

    def test_model_outside_allowlist_is_not_blocked(self):
        c = collector(models=[MODEL])
        fn = Mock(return_value=7)
        self.assertEqual(c.observe(dashboard.MODELS[1], fn), 7)
        fn.assert_called_once_with()
        self.assertEqual(c.document()["events"], [])

    def test_original_failure_timeout_and_cancelled(self):
        c = collector()
        for error, outcome in [
            (RuntimeError("secret"), "failure"),
            (TimeoutError("secret"), "timeout"),
            (asyncio.CancelledError("secret"), "cancelled"),
        ]:
            fn = Mock(side_effect=error)
            with self.assertRaises(type(error)) as raised:
                c.observe(MODEL, fn)
            self.assertIs(raised.exception, error)
            fn.assert_called_once_with()
            self.assertEqual(c.document()["events"][-1]["outcome"], outcome)
        self.assertNotIn("secret", json.dumps(c.document()))

    def test_non_ordinary_interrupt_not_swallowed(self):
        c = collector()
        with self.assertRaises(KeyboardInterrupt):
            c.observe(MODEL, Mock(side_effect=KeyboardInterrupt))
        self.assertEqual(c.document()["events"], [])

    def test_cost_opt_in_and_no_payload(self):
        c = collector(capture_cost=True)
        fn = Mock(return_value={"prompt": "secret", "cost": 12})
        reader = Mock(side_effect=lambda r: r["cost"])
        self.assertIs(c.observe(MODEL, fn, cost_reader=reader), fn.return_value)
        reader.assert_called_once_with(fn.return_value)
        self.assertEqual(c.document()["events"][0]["cost_usd_micros"], 12)
        self.assertNotIn("secret", json.dumps(c.document()))
        c2 = collector()
        reader.reset_mock()
        c2.observe(MODEL, fn, cost_reader=reader)
        reader.assert_not_called()
        self.assertIsNone(c2.document()["events"][0]["cost_usd_micros"])

    def test_invalid_cost_does_not_change_outcome(self):
        c = collector(capture_cost=True)
        for value in (-1, True, 10**12 + 1, "3", None):
            self.assertEqual(
                c.observe(MODEL, lambda: 42, cost_reader=lambda _, value=value: value),
                42,
            )
            self.assertIsNone(c.document()["events"][-1]["cost_usd_micros"])
        c.observe(
            MODEL, lambda: 42, cost_reader=Mock(side_effect=ValueError("private"))
        )
        self.assertIsNone(c.document()["events"][-1]["cost_usd_micros"])

    def test_capacity_drops_without_retry(self):
        c = collector(max_events=1)
        fn = Mock(return_value=3)
        for _ in range(3):
            self.assertEqual(c.observe(MODEL, fn), 3)
        self.assertEqual(fn.call_count, 3)
        self.assertEqual(len(c.document()["events"]), 1)
        self.assertEqual(c.status()["dropped"], 2)

    def test_bad_clock_and_long_duration_drop(self):
        c = collector(max_duration_ms=100)
        self.assertEqual(c.observe(MODEL, lambda: 3), 3)
        self.assertEqual(c.status()["dropped"], 1)
        for clock in (
            Mock(side_effect=ValueError("clock")),
            Mock(side_effect=[100, 99]),
        ):
            c = m.Collector(
                m.Config(enabled=True), monotonic_ns=clock, wall_time=lambda: NOW
            )
            self.assertEqual(c.observe(MODEL, lambda: 3), 3)
            self.assertEqual(c.status()["dropped"], 1)
        self.assertEqual(c.document()["events"], [])

    def test_invalid_wall_clock_does_not_mask_failure(self):
        c = m.Collector(m.Config(enabled=True), wall_time=lambda: -1)
        error = RuntimeError("original")
        with self.assertRaises(RuntimeError) as raised:
            c.observe(MODEL, Mock(side_effect=error))
        self.assertIs(raised.exception, error)
        self.assertEqual(c.status()["dropped"], 1)

    def test_unique_ids_evidence_and_snapshot_isolation(self):
        c = collector()
        c.observe(MODEL, lambda: 1)
        c.observe(MODEL, lambda: 1)
        events = c.document()["events"]
        self.assertNotEqual(events[0]["event_sha256"], events[1]["event_sha256"])
        for event in events:
            evidence = event.pop("evidence_sha256")
            self.assertEqual(
                evidence,
                hashlib.sha256(
                    json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest(),
            )
        events.clear()
        self.assertEqual(len(c.document()["events"]), 2)

    def test_concurrent_observation(self):
        c = m.Collector(m.Config(enabled=True, max_events=20), wall_time=lambda: NOW)
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(
                list(pool.map(lambda i: c.observe(MODEL, lambda: i), range(50))),
                list(range(50)),
            )
        self.assertEqual(len(c.document()["events"]), 20)
        self.assertEqual(c.status()["dropped"], 30)
        self.assertEqual(len({r["event_sha256"] for r in c.document()["events"]}), 20)
        dashboard.summarize(c.document(), now=NOW)

    def test_async_observation_success_timeout_and_cancel(self):
        async def scenario():
            c = collector()

            async def ok():
                return 7

            self.assertEqual(await c.observe_async(MODEL, ok), 7)
            for exc in (TimeoutError("private"), asyncio.CancelledError("private")):

                async def bad(exc=exc):
                    raise exc

                with self.assertRaises(type(exc)) as raised:
                    await c.observe_async(MODEL, bad)
                self.assertIs(raised.exception, exc)
            self.assertEqual(
                [e["outcome"] for e in c.document()["events"]],
                ["success", "timeout", "cancelled"],
            )

        asyncio.run(scenario())

    def test_async_disabled_no_clock(self):
        async def scenario():
            clock = Mock(side_effect=AssertionError("clock"))
            c = m.Collector(m.Config(), monotonic_ns=clock)

            async def call():
                return 8

            self.assertEqual(await c.observe_async(MODEL, call), 8)
            clock.assert_not_called()

        asyncio.run(scenario())

    def test_actual_async_cancellation(self):
        async def scenario():
            c = collector()
            entered = asyncio.Event()

            async def call():
                entered.set()
                await asyncio.Future()

            task = asyncio.create_task(c.observe_async(MODEL, call))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(c.document()["events"][0]["outcome"], "cancelled")

        asyncio.run(scenario())

    def test_status_no_production_claim(self):
        c = collector()
        self.assertFalse(c.status()["provider_independently_verified"])
        self.assertFalse(c.status()["billing_verified"])
        self.assertFalse(c.status()["production_ready"])
        self.assertFalse(c.status()["extra_calls_authorized"])
