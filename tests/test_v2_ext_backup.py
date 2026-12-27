import hashlib
import os
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from scripts import v2_ext_backup as b


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "state"
        self.source.mkdir(mode=0o700)
        self.store = self.root / "backups"
        self.store.mkdir(mode=0o700)
        self.target = self.root / "restores"
        self.target.mkdir(mode=0o700)
        self.put("run/state.json", b'{"stage":"paused"}')
        self.put("history.json", b"[]")

    def put(self, name, data):
        p = self.source / name
        p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        p.write_bytes(data)
        p.chmod(0o600)
        return p

    def controller(self, **kw):
        return b.Backup(
            b.Config(enabled=True, paths=("run/state.json", "history.json"), **kw),
            self.source,
            self.store,
        )

    def create(self, **kw):
        return self.controller(**kw).tick(now=100, last_success=None, quiescent=True)

    def restore(self, result, **kw):
        return self.controller(allow_restore=True, **kw).restore(
            self.store / result["archive"], result["sha256"], self.target
        )

    def test_disabled_no_io(self):
        c = b.Backup(b.Config(), Path("/missing"), Path("/missing"))
        self.assertEqual(
            c.tick(now=None, last_success=None, quiescent=False), {"status": "disabled"}
        )
        self.assertEqual(
            c.restore(Path("/missing"), "bad", Path("/missing")), {"status": "disabled"}
        )

    def test_configuration(self):
        for opts in (
            {"enabled": 1},
            {"enabled": True},
            {"paths": ["../x"]},
            {"paths": ["a", "a/b"]},
            {"paths": ["a", "a"]},
            {"paths": [".env"]},
            {"paths": ["a\\b"]},
            {"paths": ["/a"]},
            {"paths": ["a//b"]},
            {"interval_seconds": 0},
            {"max_total_bytes": True},
            {"allow_restore": True},
            {"unknown": 1},
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                b.Config.from_mapping(opts)

    def test_roundtrip(self):
        r = self.create()
        self.assertEqual(r["status"], "saved")
        self.assertEqual(r["files"], 2)
        self.assertEqual(
            hashlib.sha256((self.store / r["archive"]).read_bytes()).hexdigest(),
            r["sha256"],
        )
        restored = self.restore(r)
        out = self.target / restored["directory"]
        self.assertEqual((out / "run/state.json").read_bytes(), b'{"stage":"paused"}')
        self.assertEqual((out / "history.json").read_bytes(), b"[]")
        self.assertTrue((out / b.MARKER).is_file())
        self.assertFalse(restored["resume_authorized"])
        self.assertEqual((out / "history.json").stat().st_mode & 0o777, 0o600)

    def test_not_due_and_clock(self):
        c = self.controller(interval_seconds=20)
        self.assertEqual(
            c.tick(now=119, last_success=100, quiescent=False)["status"], "not_due"
        )
        with self.assertRaises(ValueError):
            c.tick(now=99, last_success=100, quiescent=True)
        self.assertEqual(
            c.tick(now=120, last_success=100, quiescent=True)["status"], "saved"
        )

    def test_requires_quiescent(self):
        with self.assertRaises(ValueError):
            self.controller().tick(now=100, last_success=None, quiescent=False)
        self.assertEqual(list(self.store.iterdir()), [])

    def test_restore_disabled(self):
        r = self.create()
        self.assertEqual(
            self.controller().restore(
                self.store / r["archive"], r["sha256"], self.target
            ),
            {"status": "restore_disabled"},
        )

    def test_wrong_digest(self):
        r = self.create()
        r["sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            self.restore(r)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_missing_file(self):
        (self.source / "history.json").unlink()
        with self.assertRaises((ValueError, OSError)):
            self.create()
        self.assertEqual(list(self.store.iterdir()), [])

    def test_symlink_file(self):
        p = self.source / "history.json"
        p.unlink()
        p.symlink_to(self.source / "run/state.json")
        with self.assertRaises((ValueError, OSError)):
            self.create()

    def test_symlink_directory(self):
        (self.source / "run/state.json").unlink()
        (self.source / "run").rmdir()
        (self.source / "run").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises((ValueError, OSError)):
            self.create()

    def test_hardlink(self):
        os.link(self.source / "history.json", self.root / "other")
        with self.assertRaises(ValueError):
            self.create()

    def test_public_source_file(self):
        (self.source / "history.json").chmod(0o644)
        with self.assertRaises(ValueError):
            self.create()

    def test_budget(self):
        with self.assertRaises(ValueError):
            self.create(max_total_bytes=3)

    def test_allowlist_only(self):
        self.put("private.json", b"SECRET")
        r = self.create()
        with zipfile.ZipFile(self.store / r["archive"]) as z:
            self.assertEqual(
                set(z.namelist()), {b.MANIFEST, "run/state.json", "history.json"}
            )
            self.assertNotIn(b"SECRET", z.read(b.MANIFEST))

    def test_tampered_manifest(self):
        r = self.create()
        p = self.store / r["archive"]
        with zipfile.ZipFile(p) as z:
            rows = {n: z.read(n) for n in z.namelist()}
        rows["history.json"] = b"changed"
        self.rewrite(p, rows)
        r["sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            self.restore(r)

    def rewrite(self, p, rows):
        with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_STORED) as z:
            for n, v in rows.items():
                z.writestr(n, v)

    def test_traversal_member(self):
        r = self.create()
        p = self.store / r["archive"]
        with zipfile.ZipFile(p, "a") as z:
            z.writestr("../escape", b"no")
        r["sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):
            self.restore(r)
        self.assertFalse((self.root / "escape").exists())

    def test_repeat_no_overwrite(self):
        r = self.create()
        one = self.restore(r)
        two = self.restore(r)
        self.assertNotEqual(one["directory"], two["directory"])
        self.assertEqual(len(list(self.target.iterdir())), 2)

    def test_failed_publish(self):
        with patch.object(b.os, "link", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                self.create()
        self.assertEqual(list(self.store.iterdir()), [])

    def test_failed_restore(self):
        r = self.create()
        with patch.object(b, "_write_new", side_effect=OSError("failure")):
            with self.assertRaises(OSError):
                self.restore(r)
        self.assertEqual(list(self.target.iterdir()), [])

    def test_archive_private(self):
        r = self.create()
        (self.store / r["archive"]).chmod(0o644)
        with self.assertRaises(ValueError):
            self.restore(r)

    def test_invalid_restore_root(self):
        r = self.create()
        self.target.chmod(0o755)
        with self.assertRaises(ValueError):
            self.restore(r)

    def test_restore_after_source_loss(self):
        r = self.create()
        shutil.rmtree(self.source)
        self.assertEqual(self.restore(r)["status"], "restored_for_review")

    def test_deep_private_directories(self):
        p = self.put("a/b/c.json", b"1")
        p.parent.parent.chmod(0o700)
        c = b.Backup(
            b.Config(enabled=True, allow_restore=True, paths=("a/b/c.json",)),
            self.source,
            self.store,
        )
        r = c.tick(now=100, last_success=None, quiescent=True)
        out = (
            self.target
            / c.restore(self.store / r["archive"], r["sha256"], self.target)[
                "directory"
            ]
        )
        self.assertEqual((out / "a").stat().st_mode & 0o777, 0o700)
        self.assertEqual((out / "a/b").stat().st_mode & 0o777, 0o700)

    def test_no_target_overlap(self):
        r = self.create()
        with self.assertRaises(ValueError):
            self.controller(allow_restore=True).restore(
                self.store / r["archive"], r["sha256"], self.source
            )
