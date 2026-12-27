import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import (
    v2_ext_central_config as central,
)
from scripts import (
    v2_ext_orchestrator as o,
)
from scripts import (
    v2_ext_performance as p,
)

A, B, C = p.MODELS


def build(modules=None, ops=(), *, enabled=True, active=A, **kw):
    cfg = central.parse(
        json.dumps(
            {"enabled": enabled, "active_model": active, "modules": modules or {}}
        ).encode()
    )
    return o.Orchestrator(cfg, o.Config(enabled=enabled, operations=tuple(ops)), **kw)


class OrchestratorTests(unittest.TestCase):
    def test_default_closed(self):
        r = o.Orchestrator(central.parse(b"{}"), o.Config())
        self.assertFalse(r.status()["production_ready"])
        self.assertEqual(r.status()["operations"], [])
        with self.assertRaises(PermissionError):
            r.performance(now=100)

    def test_invalid_policy(self):
        for data in (
            {"enabled": 1},
            {"operations": ["unknown"]},
            {"operations": ["performance", "performance"]},
            {"operations": ["performance"]},
            {"typo": True},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                o.Config.from_mapping(data)

    def test_disabled_module_rejected(self):
        with self.assertRaises(ValueError):
            build({}, ("performance",))

    def test_root_disabled_rejected(self):
        with self.assertRaises(ValueError):
            o.Orchestrator(central.parse(b"{}"), o.Config(enabled=True))

    def test_dashboard_requires_measurement(self):
        with self.assertRaises(ValueError):
            build({"dashboard_auto": {"enabled": True}}, ("dashboard_auto",))

    def test_dashboard_requires_path(self):
        with self.assertRaises(ValueError):
            build(
                {"dashboard_auto": {"enabled": True}, "measurement": {"enabled": True}},
                ("measurement", "dashboard_auto"),
            )

    def test_measurement_requires_active(self):
        with self.assertRaises(ValueError):
            build({"measurement": {"enabled": True}}, ("measurement",), active=None)

    def test_measurement_single_model_and_authorization(self):
        r = build({"measurement": {"enabled": True}}, ("measurement",))
        call = Mock(return_value="ok")
        for model, authorized in ((A, False), (B, True), (A, 1)):
            with self.assertRaises(PermissionError):
                r.observe_existing(model, call, authorized=authorized)
        call.assert_not_called()
        self.assertEqual(r.observe_existing(A, call, authorized=True), "ok")
        call.assert_called_once_with()
        self.assertEqual(r.status()["measurement"]["stored"], 1)

    def test_measurement_exception_no_retry(self):
        r = build({"measurement": {"enabled": True}}, ("measurement",))
        call = Mock(side_effect=TimeoutError("private"))
        with self.assertRaises(TimeoutError):
            r.observe_existing(A, call, authorized=True)
        call.assert_called_once_with()
        self.assertEqual(r.status()["measurement"]["stored"], 1)
        self.assertNotIn("private", str(r.status()))

    def test_dashboard_real_integration(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "dashboard"
            r = build(
                {"measurement": {"enabled": True}, "dashboard_auto": {"enabled": True}},
                ("measurement", "dashboard_auto"),
                dashboard_root=root,
            )
            self.assertFalse(root.exists())
            r.observe_existing(A, lambda: "ok", authorized=True)
            self.assertEqual(r.refresh_dashboard()["status"], "published")
            self.assertEqual(
                json.loads((root / "history.json").read_text())["events"][0]["model"], A
            )
            self.assertEqual(r.refresh_dashboard()["status"], "not_due")

    def test_performance_actual(self):
        r = build({"performance": {"enabled": True, "days": 3}}, ("performance",))
        result = r.performance(now=100)
        self.assertEqual(result["input_events"], 0)

    def test_architecture_and_dependencies(self):
        r = build(
            {"architecture": {"enabled": True}, "dependencies": {"enabled": True}},
            ("architecture", "dependencies"),
        )
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.py").write_text("import os\n")
            (root / "requirements.txt").write_text("requests==2.31.0\n")
            self.assertIsInstance(r.architecture(root), dict)
            self.assertEqual(len(r.dependencies(root)["dependencies"]), 1)

    def test_live_requires_explicit_transport_and_approval(self):
        r = build(
            {"dependencies_live": {"enabled": True, "allow_network": True}},
            ("dependencies_live",),
        )
        transport = Mock()
        with self.assertRaises(PermissionError):
            r.dependencies_live(Path("."), transport=transport, authorized=False)
        transport.assert_not_called()
        with self.assertRaises(ValueError):
            r.dependencies_live(Path("."), transport=None, authorized=True)

    def test_telegram_requires_backend(self):
        with self.assertRaises(ValueError):
            build(
                {"telegram_control": {"enabled": True, "operator_id": 1}},
                ("telegram_control",),
            )

    def test_selection_read_only(self):
        r = build({"selection": {"enabled": True}}, ("selection",))
        result = r.selection_preview(quotas={}, now=100)
        self.assertIsNone(result["recommended_model"])
        self.assertEqual(r.status()["active_model"], A)
        self.assertFalse(r.status()["production_ready"])

    def test_no_qualification_without_approval(self):
        r = build({"qualification_final": {"enabled": True}}, ("qualification_final",))
        with patch.object(o.qualification, "run") as run:
            with self.assertRaises(PermissionError):
                r.qualify(Path("."), {}, authorized=False)
            run.assert_not_called()

    def test_health_requires_selection_operation(self):
        with self.assertRaises(ValueError):
            build(
                {"selection": {"enabled": True}, "provider_health": {"enabled": True}},
                ("provider_health",),
            )

    def test_configuration_revalidated(self):
        original = central.parse(b"{}")
        fake = central.Central(original.canonical, True, (A,), A)
        with self.assertRaises(ValueError):
            o.Orchestrator(fake, o.Config())

    def test_async_measurement(self):
        import asyncio

        r = build({"measurement": {"enabled": True}}, ("measurement",))
        calls = []

        async def run():
            calls.append(1)
            return 42

        self.assertEqual(
            asyncio.run(r.observe_existing_async(A, run, authorized=True)), 42
        )
        self.assertEqual(calls, [1])
        self.assertEqual(r.status()["measurement"]["stored"], 1)

    def test_health_local_coverage_never_assumed(self):
        r = build(
            {"selection": {"enabled": True}, "provider_health": {"enabled": True}},
            ("selection", "provider_health"),
        )
        result = r.health_preview(
            quotas={}, now=100, revision="r1", coverage_complete=True
        )
        self.assertEqual(result["status"], "coverage_incomplete")
        self.assertFalse(result["approval_required"])

    def test_telegram_confirmed_backend(self):
        from scripts import v2_ext_telegram_control as t

        backend = Mock()
        backend.snapshot.return_value = t.Snapshot("idle", 1)
        backend.request.return_value = True
        r = build(
            {
                "telegram_control": {
                    "enabled": True,
                    "operator_id": 123,
                    "allowed_actions": ["start"],
                }
            },
            ("telegram_control",),
            telegram_backend=backend,
            telegram_started=100,
        )

        def msg(i, text):
            return {
                "update_id": i,
                "message": {
                    "from": {"id": 123, "is_bot": False},
                    "chat": {"id": 123, "type": "private"},
                    "date": 100,
                    "text": text,
                },
            }

        with self.assertRaises(PermissionError):
            r.telegram_update(msg(1, "/lancer"), now=100, authorized=False)
        backend.snapshot.assert_not_called()
        token = r.telegram_update(msg(1, "/lancer"), now=100, authorized=True).split()[
            -1
        ]
        backend.request.assert_not_called()
        update = msg(2, "/confirmer " + token)
        self.assertIn(
            "enregistrée", r.telegram_update(update, now=100, authorized=True)
        )
        self.assertIsNone(r.telegram_update(update, now=100, authorized=True))
        self.assertEqual(backend.request.call_count, 1)

    def test_backup_roundtrip_no_resume(self):
        with tempfile.TemporaryDirectory() as d:
            source, store, target = [Path(d) / s for s in ("source", "store", "target")]
            for path in (source, store, target):
                path.mkdir(mode=0o700)
            state = source / "state.json"
            state.write_text("{}")
            state.chmod(0o600)
            r = build(
                {
                    "backup": {
                        "enabled": True,
                        "allow_restore": True,
                        "paths": ["state.json"],
                    }
                },
                ("backup",),
                backup_source=source,
                backup_store=store,
            )
            with self.assertRaises(PermissionError):
                r.backup_tick(
                    now=100, last_success=None, quiescent=True, authorized=False
                )
            self.assertEqual(list(store.iterdir()), [])
            saved = r.backup_tick(
                now=100, last_success=None, quiescent=True, authorized=True
            )
            restored = r.restore(
                store / saved["archive"], saved["sha256"], target, authorized=True
            )
            self.assertFalse(restored["resume_authorized"])
            self.assertEqual(
                (target / restored["directory"] / "state.json").read_text(), "{}"
            )

    def test_audit_dispatch_once_and_signed_report(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        from scripts import v2_ext_independent_audit as a

        key = Ed25519PrivateKey.generate()
        r = build(
            {
                "independent_audit": {
                    "enabled": True,
                    "allow_dispatch": True,
                    "reviewer_id": "reviewer",
                    "model": "claude-review",
                    "public_key_hex": key.public_key()
                    .public_bytes(Encoding.Raw, PublicFormat.Raw)
                    .hex(),
                    "scopes": ["regression"],
                }
            },
            ("independent_audit",),
        )
        ctx = dict(candidate_sha256="a" * 64, evidence={"tests": "b" * 64})
        req = r.audit_prepare(**ctx, now=100)
        send = Mock(return_value="receipt")
        with self.assertRaises(PermissionError):
            r.audit_dispatch(
                req["approval_token"], send, **ctx, now=101, authorized=False
            )
        send.assert_not_called()
        self.assertEqual(
            r.audit_dispatch(
                req["approval_token"], send, **ctx, now=101, authorized=True
            ),
            "receipt",
        )
        with self.assertRaises(ValueError):
            r.audit_dispatch(
                req["approval_token"], send, **ctx, now=101, authorized=True
            )
        send.assert_called_once_with(req["request"])
        report = dict(
            schema="v3-audit-report/1",
            request_sha256=a.digest(req["request"]),
            reviewer_id="reviewer",
            model="claude-review",
            completed_at=101,
            checks={"regression": "pass"},
            findings=[],
        )
        result = r.audit_accept(
            report, key.sign(a.canonical(report)).hex(), **ctx, now=102
        )
        self.assertFalse(result["claude_execution_verified"])
        self.assertFalse(result["production_ready"])

    def test_advanced_actual(self):
        r = build(
            {"architecture_advanced": {"enabled": True}}, ("architecture_advanced",)
        )
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a.py").write_text(
                'import importlib\nimportlib.import_module("b")\n'
            )
            (root / "b.py").write_text("pass\n")
            self.assertIsInstance(r.architecture_advanced(root), dict)

    def test_live_injected_transport_respects_allowlist(self):
        r = build(
            {
                "dependencies_live": {
                    "enabled": True,
                    "allow_network": True,
                    "public_packages": ["PyPI:demo"],
                    "registry_enabled": False,
                }
            },
            ("dependencies_live",),
        )
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "requirements.txt").write_text("demo==1.0\nprivate-package==2.0\n")
            transport = Mock(return_value={})
            result = r.dependencies_live(root, transport=transport, authorized=True)
            transport.assert_called_once()
            self.assertNotIn("private-package", str(transport.call_args))
            self.assertFalse(result["security_qualification_complete"])

    def test_qualify_forwards_only_after_authorization(self):
        r = build(
            {"qualification_final": {"enabled": True, "test_timeout_seconds": 99}},
            ("qualification_final",),
        )
        with patch.object(
            o.qualification, "run", return_value={"production_ready": False}
        ) as run:
            self.assertFalse(
                r.qualify(Path("."), {}, authorized=True)["production_ready"]
            )
            self.assertEqual(run.call_args.args[2].test_timeout_seconds, 99)
