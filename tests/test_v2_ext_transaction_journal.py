import asyncio
import concurrent.futures
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import v2_ext_transaction_journal as j

D = hashlib.sha256(b"config").hexdigest()
F = hashlib.sha256(b"request").hexdigest()
E = hashlib.sha256(b"evidence").hexdigest()


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = j.Config(
            enabled=True, operations=("measurement", "telegram_control")
        )
        self.store = j.Journal(self.root, self.cfg, create=True)

    def run_op(self, fn=lambda: 7, **overrides):
        args = dict(
            operation_id="job-1",
            operation="measurement",
            config_sha256=D,
            request_sha256=F,
            authorized=True,
        )
        args.update(overrides)
        return self.store.execute(fn, **args)

    def test_disabled_no_file(self):
        sub = self.root / "absent"
        with self.assertRaises(PermissionError):
            j.Journal(sub, j.Config())
        self.assertFalse(sub.exists())

    def test_invalid_config(self):
        for kwargs in (
            {"enabled": 1},
            {"operations": ("measurement",)},
            {"enabled": True, "operations": ("nope",)},
            {"enabled": True, "operations": ("measurement", "measurement")},
            {"max_records": 0},
            {"busy_timeout_ms": True},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                j.Config(**kwargs)

    def test_mapping(self):
        self.assertEqual(
            j.Config.from_mapping(
                {"enabled": True, "operations": ["measurement"]}
            ).operations,
            ("measurement",),
        )
        with self.assertRaises(ValueError):
            j.Config.from_mapping({"unknown": 1})

    def test_success_restart(self):
        self.assertEqual(self.run_op(), 7)
        other = j.Journal(self.root, self.cfg)
        self.assertEqual(other.status("job-1")["state"], "completed")
        self.assertFalse(other.status("job-1")["retry_allowed"])

    def test_duplicate_never_runs(self):
        self.run_op()
        with self.assertRaises(j.DuplicateOperation):
            self.run_op(lambda: self.fail("duplicate"))

    def test_identity_conflict(self):
        self.run_op()
        with self.assertRaises(j.IdentityConflict):
            self.run_op(request_sha256=E)
        with self.assertRaises(j.IdentityConflict):
            self.run_op(config_sha256=E)
        with self.assertRaises(j.IdentityConflict):
            self.run_op(operation="telegram_control")

    def test_unauthorized(self):
        with self.assertRaises(PermissionError):
            self.run_op(authorized=False)
        with self.assertRaises(PermissionError):
            self.run_op(authorized=1)
        self.assertIsNone(self.store.status("job-1"))

    def test_unlisted_operation(self):
        with self.assertRaises(PermissionError):
            self.run_op(operation="backup")

    def test_invalid_identity(self):
        for kwargs in (
            {"operation_id": "../x"},
            {"request_sha256": "secret"},
            {"config_sha256": "x"},
        ):
            with self.assertRaises(ValueError):
                self.run_op(**kwargs)

    def test_exception_uncertain(self):
        def fail():
            raise RuntimeError("secret payload")

        with self.assertRaises(RuntimeError):
            self.run_op(fail)
        status = self.store.status("job-1")
        self.assertEqual(status["state"], "uncertain")
        self.assertNotIn("secret", str(status))
        with self.assertRaises(j.DuplicateOperation):
            self.run_op()

    def test_concurrent_claim(self):
        def attempt(_):
            try:
                return self.run_op()
            except j.DuplicateOperation:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            values = list(pool.map(attempt, range(16)))
        self.assertEqual(values.count(7), 1)

    def test_capacity_fail_closed(self):
        self.store = j.Journal(
            self.root,
            j.Config(enabled=True, operations=("measurement",), max_records=1),
        )
        self.run_op()
        with self.assertRaises(j.CapacityExceeded):
            self.run_op(operation_id="job-2")
        self.assertEqual(self.store.status("job-1")["state"], "completed")

    def crash(self):
        code = """import os, sys
from pathlib import Path
from scripts import v2_ext_transaction_journal as j
s=j.Journal(Path(sys.argv[1]),j.Config(enabled=True,operations=('measurement',)))
s.execute(lambda: os._exit(23),operation_id='job-1',operation='measurement',config_sha256=sys.argv[2],request_sha256=sys.argv[3],authorized=True)
"""
        r = subprocess.run(
            [sys.executable, "-c", code, str(self.root), D, F],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            timeout=20,
        )
        self.assertEqual(r.returncode, 23)

    def test_crash_blocks_replay(self):
        self.crash()
        other = j.Journal(self.root, self.cfg)
        self.assertEqual(other.status("job-1")["state"], "in_progress")
        self.assertEqual(len(other.pending()), 1)
        with self.assertRaises(j.DuplicateOperation):
            self.run_op()

    def test_crash_requires_quiescence(self):
        self.crash()
        with self.assertRaises(PermissionError):
            self.store.mark_interrupted("job-1", authorized=True, quiescent=False)
        self.store.mark_interrupted("job-1", authorized=True, quiescent=True)
        self.assertEqual(self.store.status("job-1")["state"], "uncertain")

    def test_reconciliation_requires_evidence(self):
        self.crash()
        with self.assertRaises(ValueError):
            self.store.reconcile(
                "job-1", outcome="completed", evidence_sha256=E, authorized=True
            )
        self.store.mark_interrupted("job-1", authorized=True, quiescent=True)
        with self.assertRaises(ValueError):
            self.store.reconcile(
                "job-1", outcome="completed", evidence_sha256="x", authorized=True
            )
        with self.assertRaises(PermissionError):
            self.store.reconcile(
                "job-1", outcome="completed", evidence_sha256=E, authorized=False
            )
        self.store.reconcile(
            "job-1", outcome="not_executed", evidence_sha256=E, authorized=True
        )
        self.assertEqual(self.store.status("job-1")["state"], "reconciled_not_executed")
        with self.assertRaises(j.DuplicateOperation):
            self.run_op()
        with self.assertRaises(ValueError):
            self.store.reconcile(
                "job-1", outcome="completed", evidence_sha256=E, authorized=True
            )

    def test_async_success(self):
        async def fn():
            return 11

        result = asyncio.run(
            self.store.execute_async(
                fn,
                operation_id="async-1",
                operation="measurement",
                config_sha256=D,
                request_sha256=F,
                authorized=True,
            )
        )
        self.assertEqual(result, 11)
        self.assertEqual(self.store.status("async-1")["state"], "completed")

    def test_async_cancel_uncertain(self):
        async def fn():
            raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(
                self.store.execute_async(
                    fn,
                    operation_id="async-1",
                    operation="measurement",
                    config_sha256=D,
                    request_sha256=F,
                    authorized=True,
                )
            )
        self.assertEqual(self.store.status("async-1")["state"], "uncertain")

    def test_private_db(self):
        self.assertEqual((self.root / "journal.sqlite3").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.pending(), [])

    def test_symlink_refused(self):
        sub = self.root / "other"
        sub.mkdir(mode=0o700)
        (sub / "journal.sqlite3").symlink_to(self.root / "journal.sqlite3")
        with self.assertRaises(ValueError):
            j.Journal(sub, self.cfg)

    def test_public_root_refused(self):
        sub = self.root / "public"
        sub.mkdir(mode=0o755)
        with self.assertRaises(ValueError):
            j.Journal(sub, self.cfg)

    def test_missing_journal_not_recreated(self):
        (self.root / "journal.sqlite3").unlink()
        with self.assertRaises(ValueError):
            j.Journal(self.root, self.cfg)
        self.assertFalse((self.root / "journal.sqlite3").exists())

    def test_no_reinitialization(self):
        self.run_op()
        with self.assertRaises(FileExistsError):
            j.Journal(self.root, self.cfg, create=True)
        self.assertEqual(self.store.status("job-1")["state"], "completed")

    def test_actual_c3_integration(self):
        from tests.test_v2_ext_orchestrator import A, build

        facade = build(
            {"measurement": {"enabled": True}, "telegram_control": {"enabled": False}},
            ("measurement",),
        )
        journal = j.Journal(
            self.root, j.Config(enabled=True, operations=("measurement",))
        )
        adapter = j.TransactionalOrchestrator(facade, journal)

        def run():
            return adapter.execute(
                "observe_existing",
                A,
                lambda: "ok",
                operation_id="real-1",
                request_sha256=F,
                authorized=True,
            )

        self.assertEqual(run(), "ok")
        with self.assertRaises(j.DuplicateOperation):
            run()
        self.assertEqual(facade.status()["measurement"]["stored"], 1)
        self.assertEqual(
            journal.status("real-1")["config_sha256"], facade.status()["config_sha256"]
        )

    def test_c3_policy_and_method_rejection(self):
        from tests.test_v2_ext_orchestrator import build

        facade = build({"measurement": {"enabled": True}}, ("measurement",))
        with self.assertRaises(ValueError):
            j.TransactionalOrchestrator(facade, self.store)
        adapter = j.TransactionalOrchestrator(
            facade,
            j.Journal(self.root, j.Config(enabled=True, operations=("measurement",))),
        )
        with self.assertRaises(ValueError):
            adapter.execute(
                "status", operation_id="real-1", request_sha256=F, authorized=True
            )
        self.assertIsNone(self.store.status("real-1"))
