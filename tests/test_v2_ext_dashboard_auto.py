import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts import v2_ext_dashboard_auto as a
from scripts import v2_ext_measurement as m
from scripts import v2_ext_performance as p

NOW = 1_800_000_000


def event(n, timestamp=NOW, source="synthetic"):
    return dict(
        event_sha256=f"{n:064x}",
        evidence_sha256="f" * 64,
        model=p.MODELS[0],
        source=source,
        observed_at=timestamp,
        outcome="success",
        duration_ms=1,
        cost_usd_micros=None,
    )


def doc(*rows):
    return {"schema": "v3-performance-events/1", "events": list(rows)}


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "private"
        self.tick = 0
        self.now = NOW
        self.source = Mock(return_value=doc(event(1)))

    def service(self, **kwargs):
        return a.Dashboard(
            a.Config.from_mapping({"enabled": True, **kwargs}),
            self.root,
            monotonic=lambda: self.tick,
            wall=lambda: self.now,
        )

    def test_disabled(self):
        d = a.Dashboard(
            a.Config(), self.root, monotonic=Mock(side_effect=AssertionError)
        )
        self.assertEqual(d.refresh(self.source)["status"], "disabled")
        self.source.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_config(self):
        for change in (
            {"enabled": 1},
            {"interval_seconds": 0},
            {"days": 91},
            {"retention_days": 13},
            {"max_events": 20001},
            {"format": "xml"},
            {"sources": ["bad"]},
            {"sources": []},
            {"sources": "synthetic"},
            {"oops": True},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                a.Config.from_mapping(change)

    def test_interval(self):
        d = self.service(interval_seconds=10)
        self.assertEqual(d.refresh(self.source)["status"], "published")
        self.tick = 9
        self.assertEqual(d.refresh(self.source)["status"], "not_due")
        self.tick = 10
        self.assertEqual(d.refresh(self.source)["status"], "published")
        self.assertEqual(self.source.call_count, 2)

    def test_restart_and_dedup(self):
        self.service().refresh(self.source)
        self.source.return_value = doc(event(1), event(2))
        self.service().refresh(self.source)
        report = json.loads((self.root / "latest.json").read_text())
        self.assertEqual(report["input_events"], 2)
        self.assertEqual(report["groups"][0]["current"]["cost_missing"], 2)
        self.assertIsNone(report["groups"][0]["current"]["total_cost_usd_micros"])
        self.assertFalse(report["production_ready"])

    def test_conflicting_identity_preserves_files(self):
        self.service().refresh(self.source)
        before = {f.name: f.read_bytes() for f in self.root.iterdir() if f.is_file()}
        changed = event(1)
        changed["duration_ms"] = 2
        with self.assertRaises(ValueError):
            self.service().refresh(lambda: doc(changed))
        self.assertEqual(
            before, {f.name: f.read_bytes() for f in self.root.iterdir() if f.is_file()}
        )

    def test_retention(self):
        d = self.service(days=1, retention_days=2)
        d.refresh(lambda: doc(event(1, NOW - 2 * p.DAY), event(2, NOW - 2 * p.DAY + 1)))
        self.assertEqual(
            json.loads((self.root / "latest.json").read_text())["input_events"], 1
        )

    def test_capacity_fails_closed(self):
        self.service(max_events=1).refresh(self.source)
        with self.assertRaises(ValueError):
            self.service(max_events=1).refresh(lambda: doc(event(2)))
        self.assertEqual(
            json.loads((self.root / "latest.json").read_text())["input_events"], 1
        )

    def test_filter_sources(self):
        self.service(sources=["local_observed"]).refresh(
            lambda: doc(event(1), event(2, source="local_observed"))
        )
        r = json.loads((self.root / "latest.json").read_text())
        self.assertEqual([g["source"] for g in r["groups"]], ["local_observed"])
        self.assertEqual(
            len(json.loads((self.root / "history.json").read_text())["events"]), 2
        )

    def test_html(self):
        self.service(format="html").refresh(self.source)
        report = (self.root / "latest.html").read_text()
        self.assertIn("Synthétique", report)
        self.assertIn("Content-Security-Policy", report)
        self.assertIn("Historique partiel", report)

    def test_collector(self):
        c = m.Collector(m.Config(enabled=True), wall_time=lambda: self.now)
        c.observe(p.MODELS[0], lambda: 123)
        self.service().refresh(c.document)
        self.assertEqual(
            json.loads((self.root / "latest.json").read_text())["input_events"], 1
        )

    def test_invalid_snapshot(self):
        with self.assertRaises(ValueError):
            self.service().refresh(lambda: doc(event(1), event(1)))
        self.assertFalse((self.root / "latest.json").exists())

    def test_symlink(self):
        self.root.mkdir(mode=0o700)
        target = Path(self.tmp.name) / "target"
        target.write_text("safe")
        (self.root / "latest.json").symlink_to(target)
        with self.assertRaises(ValueError):
            self.service().refresh(self.source)
        self.assertEqual(target.read_text(), "safe")

    def test_insecure_dir(self):
        self.root.mkdir(mode=0o755)
        with self.assertRaises(ValueError):
            self.service().refresh(self.source)

    def test_corrupt_history(self):
        self.root.mkdir(mode=0o700)
        path = self.root / "history.json"
        path.write_text("broken")
        path.chmod(0o600)
        with self.assertRaises(ValueError):
            self.service().refresh(self.source)
        self.assertEqual(path.read_text(), "broken")

    def test_retry_after_source_failure(self):
        d = self.service()
        with self.assertRaises(RuntimeError):
            d.refresh(Mock(side_effect=RuntimeError))
        self.assertEqual(d.refresh(self.source)["status"], "published")

    def test_concurrent_instances(self):
        from concurrent.futures import ThreadPoolExecutor

        services = [self.service(), self.service()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda pair: pair[1].refresh(lambda: doc(event(pair[0] + 1))),
                    enumerate(services),
                )
            )
        self.assertEqual([r["status"] for r in results], ["published", "published"])
        self.assertEqual(
            json.loads((self.root / "history.json").read_text())["events"],
            [event(1), event(2)],
        )

    def test_publication_failure_retry(self):
        from unittest.mock import patch

        d = self.service()
        original = a._atomic

        def fail_latest(path, raw):
            if path.name == "latest.json":
                raise OSError("fixture publication failure")
            original(path, raw)

        with (
            patch.object(a, "_atomic", side_effect=fail_latest),
            self.assertRaises(OSError),
        ):
            d.refresh(self.source)
        self.assertTrue((self.root / "history.json").exists())
        self.assertFalse((self.root / "latest.json").exists())
        self.assertEqual(d.refresh(self.source)["reported_events"], 1)

    def test_private_permissions(self):
        self.service().refresh(self.source)
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        for path in self.root.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_clock_rollback(self):
        d = self.service()
        d.refresh(self.source)
        self.tick = -1
        with self.assertRaises(ValueError):
            d.refresh(self.source)
