import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import v2_ext_architecture as a


class ArchitectureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def put(self, name, value=""):
        p = self.root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value, encoding="utf-8")
        return p

    def scan(self):
        return a.analyze(self.root)

    def test_absolute_and_relative_cycle(self):
        self.put("pkg/__init__.py")
        self.put("pkg/a.py", "from . import b\n")
        self.put("pkg/b.py", "import pkg.a\n")
        r = self.scan()
        self.assertEqual(r["cycles"], [["pkg/a.py", "pkg/b.py"]])
        self.assertIn({"from": "pkg/b.py", "to": "pkg/a.py"}, r["edges"])

    def test_src_layout(self):
        self.put("src/pkg/a.py", "from pkg import b")
        self.put("src/pkg/b.py")
        self.assertIn(
            {"from": "src/pkg/a.py", "to": "src/pkg/b.py"}, self.scan()["edges"]
        )

    def test_external_and_unknown_relative(self):
        self.put("pkg/a.py", "import os\nfrom .missing import x\nimport thirdparty")
        r = self.scan()
        self.assertEqual(r["counts"]["external_or_unresolved_absolute"], 2)
        self.assertEqual(r["counts"]["unresolved_relative"], 1)

    def test_no_source_or_execution(self):
        marker = self.root / "marker"
        self.put("a.py", f'open({str(marker)!r}, "w").write("SECRET_PRIVATE")\n')
        r = self.scan()
        self.assertFalse(marker.exists())
        self.assertNotIn("SECRET_PRIVATE", json.dumps(r))
        self.assertNotIn(str(self.root), json.dumps(r))

    def test_excluded_and_symlink(self):
        self.put(".git/a.py", "invalid code!")
        self.put(".venv/a.py")
        self.put("node_modules/b.py")
        self.put(".secret/a.py")
        self.put("a.py")
        (self.root / "link.py").symlink_to(self.root / "a.py")
        self.assertEqual([x["path"] for x in self.scan()["files"]], ["a.py"])

    def test_syntax_error_and_js_inventory(self):
        self.put("broken.py", "invalid code!")
        self.put("worker.mjs", 'import x from "./x.mjs"')
        r = self.scan()
        self.assertFalse(r["python_analysis_complete"])
        self.assertEqual(r["counts"]["python_parse_errors"], 1)
        self.assertEqual(r["counts"]["js_ts_inventory_only"], 1)
        self.assertFalse(r["repository_analysis_complete"])

    def test_ambiguity_not_guessed(self):
        self.put("a.py", "import shared")
        self.put("shared.py")
        self.put("src/shared.py")
        r = self.scan()
        self.assertEqual(r["counts"]["ambiguous_imports"], 1)
        self.assertFalse(r["edges"])

    def test_nested_imports_and_dynamic(self):
        self.put("a.py", 'def f():\n import b\n __import__("b")\n')
        self.put("b.py")
        r = self.scan()
        self.assertEqual(r["edges"], [{"from": "a.py", "to": "b.py"}])
        self.assertEqual(r["counts"]["dynamic_import_sites"], 1)

    @unittest.skipUnless(
        os.environ.get("V2_TEST_TYPESCRIPT"),
        "trusted TypeScript compiler not configured",
    )
    def test_js_ts_parser_cycles_and_dynamic(self):
        self.put(
            "ecc/a.mjs", 'import {b} from "./b"; export const a = 1; import(variable);'
        )
        self.put("ecc/b.ts", 'export {a as b} from "./a.mjs";')
        self.put("ecc/broken.ts", "const = ;")
        self.put("ecc/other.cjs", 'require("pkg"); require("./missing");')
        r = a.analyze(
            self.root, typescript_module=Path(os.environ["V2_TEST_TYPESCRIPT"])
        )
        self.assertEqual(r["cycles"], [["ecc/a.mjs", "ecc/b.ts"]])
        self.assertEqual(r["counts"]["js_ts_parsed"], 3)
        self.assertEqual(r["counts"]["js_ts_parse_errors"], 1)
        self.assertEqual(r["counts"]["js_ts_dynamic_sites"], 1)
        self.assertEqual(r["counts"]["js_ts_external_or_unresolved"], 1)
        self.assertEqual(r["counts"]["js_ts_unresolved_relative"], 1)
        self.assertFalse(r["repository_analysis_complete"])

    def test_compiler_inside_repo_refused(self):
        compiler = self.put("compiler.cjs", 'throw new Error("must not execute")')
        with self.assertRaises(ValueError):
            a.analyze(self.root, typescript_module=compiler)

    def test_unresolved_does_not_claim_complete(self):
        self.put("a.py", "import unknown")
        r = self.scan()
        self.assertTrue(r["python_parse_complete"])
        self.assertFalse(r["python_analysis_complete"])

    def test_self_cycle(self):
        self.put("a.py", "import a")
        self.assertEqual(self.scan()["cycles"], [["a.py"]])

    def test_deterministic_and_metrics(self):
        self.put("b.py", "import a\nimport a")
        self.put("a.py")
        r = self.scan()
        self.assertEqual(r, self.scan())
        self.assertEqual(r["files"][0]["fan_in"], 1)
        self.assertEqual(r["files"][1]["fan_out"], 1)

    def test_max_source_bytes(self):
        self.put("a.py", "#" + "x" * 100)
        r = a.analyze(self.root, max_source_bytes=20)
        self.assertFalse(r["python_analysis_complete"])
        self.assertEqual(r["counts"]["python_skipped"], 1)

    def test_invalid_relative_levels(self):
        self.put("a.py", "from . import b")
        self.put("b.py")
        self.assertEqual(self.scan()["counts"]["unresolved_relative"], 1)

    def test_long_graph_no_recursion(self):
        edges = {str(i): {str(i + 1)} for i in range(1500)}
        edges["1500"] = {"0"}
        self.assertEqual(len(a.strong_cycles(edges)[0]), 1501)

    def test_cli_does_not_overwrite(self):
        self.put("a.py")
        out = self.put("existing.json", "unchanged")
        cmd = [
            sys.executable,
            "-m",
            "scripts.v2_ext_architecture",
            "--root",
            str(self.root),
            "--output",
            str(out),
        ]
        result = subprocess.run(cmd, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(out.read_text(), "unchanged")
        out.unlink()
        result = subprocess.run(cmd, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(out.read_text())["schema"], "v3-architecture/1")
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)

    def test_scan_limit_explicit_failure(self):
        self.put("a.py")
        self.put("b.py")
        with self.assertRaises(ValueError):
            a.analyze(self.root, max_files=1)

    def test_root_symlink_rejected(self):
        self.put("a.py")
        link = self.root / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            a.analyze(link)


if __name__ == "__main__":
    unittest.main()
