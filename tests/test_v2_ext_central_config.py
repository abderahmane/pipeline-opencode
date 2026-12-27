import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import v2_ext_central_config as c
from scripts import v2_ext_measurement as m
from scripts import v2_ext_performance as p
from scripts import v2_ext_selection as s


class CentralTests(unittest.TestCase):
    def test_defaults(self):
        cfg = c.parse(b"{}")
        self.assertFalse(cfg.enabled)
        self.assertIsNone(cfg.active_model)
        self.assertEqual(cfg.module("measurement"), m.Config())
        self.assertEqual(cfg.module("selection"), s.Config())
        self.assertTrue(all(not cfg.module(name).enabled for name in c.NAMES))

    def test_model_policy(self):
        model = p.MODELS[1]
        cfg = c.parse(
            json.dumps(
                {"enabled": True, "models": [model], "active_model": model}
            ).encode()
        )
        for name in ("measurement", "selection", "dashboard_auto", "performance"):
            self.assertEqual(cfg.module(name).models, (model,))
        self.assertEqual(cfg.active_model, model)

    def test_duplicate_model_source(self):
        with self.assertRaises(ValueError):
            c.parse(b'{"modules":{"selection":{"models":["x"]}}}')

    def test_invalid(self):
        for raw in (
            b'{"enabled":1}',
            b'{"oops":1}',
            b'{"models":[]}',
            b'{"active_model":[]}',
            b'{"active_model":"bad"}',
            b'{"modules":{"typo":{}}}',
            b'{"modules":{"backup":{"enabled":true}}}',
            b'{"enabled":false,"modules":{"measurement":{"enabled":true}}}',
            b'{"enabled":true,"enabled":false}',
            b'{"modules":null}',
            b'{"x":NaN}',
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                c.parse(raw)

    def test_model_validation(self):
        for models in (["unknown"], [p.MODELS[0]] * 2, [1]):
            with self.assertRaises(ValueError):
                c.parse(json.dumps({"models": models}).encode())

    def test_no_active_required_for_disabled_selection(self):
        cfg = c.parse(b'{"enabled":true}')
        self.assertIsNone(cfg.active_model)
        with self.assertRaises(ValueError):
            c.parse(b'{"enabled":true,"modules":{"selection":{"enabled":true}}}')

    def test_source_consistency(self):
        raw = {
            "enabled": True,
            "active_model": p.MODELS[0],
            "modules": {
                "measurement": {"enabled": True},
                "selection": {"enabled": True},
            },
        }
        with self.assertRaises(ValueError):
            c.parse(json.dumps(raw).encode())
        raw["modules"]["measurement"]["source"] = "local_observed"
        self.assertTrue(c.parse(json.dumps(raw).encode()).module("selection").enabled)

    def test_health_requires_selector(self):
        with self.assertRaises(ValueError):
            c.parse(
                json.dumps(
                    {
                        "enabled": True,
                        "active_model": p.MODELS[0],
                        "modules": {"provider_health": {"enabled": True}},
                    }
                ).encode()
            )

    def test_dashboard_sources(self):
        with self.assertRaises(ValueError):
            c.parse(
                b'{"enabled":true,"modules":{"measurement":{"enabled":true},"dashboard_auto":{"enabled":true,"sources":["local_observed"]}}}'
            )

    def test_telegram_duplicate(self):
        with self.assertRaises(ValueError):
            c.parse(
                b'{"enabled":true,"modules":{"telegram":{"enabled":true},"telegram_control":{"enabled":true,"operator_id":1}}}'
            )

    def test_legacy_validation(self):
        for name, settings in [
            ("architecture", {"max_files": 0}),
            ("dependencies", {"max_rows": False}),
            ("performance", {"min_sample": 99999}),
            ("performance", {"bad": 1}),
        ]:
            with self.assertRaises(ValueError):
                c.parse(json.dumps({"modules": {name: settings}}).encode())

    def test_legacy_dispatch(self):
        cfg = c.parse(
            b'{"enabled":true,"modules":{"performance":{"enabled":true,"days":3}}}'
        )
        with patch.object(p, "summarize", return_value={"ok": True}) as call:
            self.assertEqual(cfg.performance({"events": []}, now=100), {"ok": True})
            self.assertEqual(call.call_args.kwargs["days"], 3)
        self.assertIsNone(c.parse(b"{}").performance({}, now=100))

    def test_immutable_snapshot(self):
        cfg = c.parse(
            b'{"modules":{"architecture_advanced":{"aliases":{"@x/*":["src/*"]}}}}'
        )
        cfg.module("architecture_advanced").aliases["@x/*"] = ("bad/*",)
        self.assertEqual(
            cfg.module("architecture_advanced").aliases["@x/*"], ("src/*",)
        )
        self.assertEqual(cfg.digest, c.parse(cfg.canonical).digest)

    def test_example(self):
        with tempfile.TemporaryDirectory() as path:
            f = Path(path) / "config.json"
            f.write_bytes(c.example())
            cfg = c.load(f)
            self.assertEqual(cfg.canonical, c.parse(cfg.canonical).canonical)
            self.assertFalse(cfg.enabled)

    def test_size(self):
        with self.assertRaises(ValueError):
            c.parse(b" " * (c.MAX_BYTES + 1))

    def test_legacy_architecture_and_dependencies(self):
        cfg = c.parse(
            b'{"enabled":true,"modules":{"architecture":{"enabled":true,"max_files":2},"dependencies":{"enabled":true,"max_rows":5}}}'
        )
        with (
            patch.object(c.arch, "analyze", return_value={}) as a,
            patch.object(c.dep, "scan", return_value={}) as d,
        ):
            cfg.architecture(Path("."))
            cfg.dependencies(Path("."))
            self.assertEqual(a.call_args.kwargs["max_files"], 2)
            self.assertEqual(d.call_args.kwargs["max_rows"], 5)
