import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts import (
    v2_ext_architecture as a,
)
from scripts import (
    v2_ext_dependencies as d,
)
from scripts import (
    v2_ext_performance as p,
)
from scripts import (
    v2_ext_telegram as t,
)


class LegacyParameters(unittest.TestCase):
    def test_telegram_disabled(self):
        api = Mock()
        ctl = t.Controller(
            42, Mock(), Mock(), started=0, config=t.Config(enabled=False)
        )
        self.assertIsNone(t.poll_once(api, ctl, None))
        api.call.assert_not_called()

    def test_telegram_polling(self):
        api = Mock()
        api.call.return_value = []
        ctl = t.Controller(
            42,
            Mock(),
            Mock(),
            started=0,
            config=t.Config(enabled=True, poll_timeout=3, poll_limit=2),
        )
        t.poll_once(api, ctl, None)
        self.assertEqual(api.call.call_args.args[1]["timeout"], 3)
        self.assertEqual(api.call.call_args.args[1]["limit"], 2)

    def test_telegram_invalid(self):
        for opts in (
            {"poll_limit": 0},
            {"confirmation_seconds": True},
            {"poll_timeout": 40, "network_timeout": 20},
        ):
            with self.assertRaises(ValueError):
                t.Config(**opts)

    def test_telegram_expiry(self):
        status = Mock(
            return_value=dict(
                synthetic=True,
                production_ready=False,
                publication_authorized=False,
                checkpoint_sha256="a" * 64,
                passed_launches=1,
                total_launches=2,
                last_status="RUNNING",
                pause_requested=False,
            )
        )
        pause = Mock(return_value=True)
        ctl = t.Controller(
            42,
            status,
            pause,
            started=0,
            config=t.Config(enabled=True, confirmation_seconds=2),
        )

        def update(seq, cmd, now):
            return {
                "update_id": seq,
                "message": {
                    "from": {"id": 42, "is_bot": False},
                    "chat": {"id": 42, "type": "private"},
                    "date": now,
                    "text": cmd,
                },
            }

        code = ctl.handle(update(1, "/pause", 10), now=10).split()[-1]
        self.assertIn(
            "expirée", ctl.handle(update(2, "/confirmer " + code, 12), now=12)
        )
        pause.assert_not_called()

    def test_performance_custom_models_threshold(self):
        event = dict(
            event_sha256="a" * 64,
            evidence_sha256="b" * 64,
            model="provider/model",
            source="synthetic",
            observed_at=99,
            outcome="success",
            duration_ms=5,
            cost_usd_micros=None,
        )
        report = p.summarize(
            {"schema": "v3-performance-events/1", "events": [event]},
            now=100,
            models=("provider/model",),
            min_sample=1,
        )
        self.assertFalse(report["groups"][0]["current"]["low_sample"])
        self.assertIn("≥ 1", p.render_html(report))

    def test_performance_reject_limits(self):
        for kw in (
            {"min_sample": 0},
            {"models": ()},
            {"max_events": True},
            {"models": ("x", "x")},
        ):
            with self.assertRaises(ValueError):
                p.summarize(
                    {"schema": "v3-performance-events/1", "events": []}, now=100, **kw
                )

    def test_performance_input_budget(self):
        with self.assertRaises(ValueError):
            p.parse_input(b"{}", max_bytes=1)

    def test_architecture_budget(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.py").write_text("import b\n")
            (root / "b.py").write_text("import a\n")
            with self.assertRaises(ValueError):
                a.analyze(root, max_entries=1)
            self.assertEqual(len(a.analyze(root, hotspot_limit=1)["hotspots"]), 1)

    def test_architecture_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            for kw in (
                {"max_entries": True},
                {"max_total_bytes": 0},
                {"hotspot_limit": 0},
                {"timeout_seconds": 0},
            ):
                with self.assertRaises(ValueError):
                    a.analyze(Path(td), **kw)

    def test_dependency_budgets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "requirements.txt").write_text("foo==1.0\nbar==2.0\n")
            with self.assertRaises(RuntimeError):
                d.scan(root, max_rows=1)
            with self.assertRaises(RuntimeError):
                d.scan(root, max_total_bytes=2)

    def test_dependency_invalid(self):
        with tempfile.TemporaryDirectory() as td:
            for kw in (
                {"max_rows": True},
                {"max_files": 0},
                {"max_file_bytes": 0},
                {"max_entries": -1},
            ):
                with self.assertRaises(ValueError):
                    d.scan(Path(td), **kw)

    def test_dashboard_propagates_report_settings(self):
        import json

        from scripts import v2_ext_dashboard_auto as dashboard

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "private"
            cfg = dashboard.Config.from_mapping(
                {"enabled": True, "models": ["provider/model"], "min_sample": 1}
            )
            event = dict(
                event_sha256="a" * 64,
                evidence_sha256="b" * 64,
                model="provider/model",
                source="synthetic",
                observed_at=99,
                outcome="success",
                duration_ms=5,
                cost_usd_micros=None,
            )
            service = dashboard.Dashboard(cfg, root, wall=lambda: 100)
            self.assertEqual(
                service.refresh(
                    lambda: {"schema": "v3-performance-events/1", "events": [event]}
                )["status"],
                "published",
            )
            report = json.loads((root / "latest.json").read_text())
            self.assertEqual(report["min_sample"], 1)
            self.assertFalse(report["groups"][0]["current"]["low_sample"])

    def test_dashboard_invalid_models(self):
        from scripts import v2_ext_dashboard_auto as dashboard

        for opts in ({"models": ["bad model"]}, {"min_sample": 0}):
            with self.assertRaises(ValueError):
                dashboard.Config.from_mapping(opts)
