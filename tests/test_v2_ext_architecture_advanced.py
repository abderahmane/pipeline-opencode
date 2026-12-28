import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import v2_ext_architecture_advanced as a

TS = os.environ.get("V2_TEST_TYPESCRIPT")


class AdvancedTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def put(self, path, content=""):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return p

    def scan(self, **opts):
        return a.analyze(self.root, a.Config(enabled=True, **opts))

    def test_disabled_no_io(self):
        with patch.object(a.base, "analyze", side_effect=AssertionError):
            self.assertEqual(
                a.analyze(Path("/nonexistent"), a.Config())["status"], "disabled"
            )

    def test_config_validation(self):
        for opts in (
            {"enabled": 1},
            {"max_files": 0},
            {"timeout_seconds": True},
            {"aliases": {"a**": ["src/*"]}},
            {"aliases": {"a": ["src/*"]}},
            {"aliases": {"a": "src/a"}},
            {"base_dir": "../outside"},
            {"tsconfig": "../outside.json"},
            {"tsconfig": "tsconfig.json", "aliases": {"a": ["a"]}},
        ):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                a.Config.from_mapping(opts)
        with self.assertRaises(ValueError):
            a.Config.from_mapping({"unknown": True})

    def test_python_literal_and_cycle(self):
        self.put("pkg/a.py", 'import importlib\nimportlib.import_module("pkg.b")\n')
        self.put("pkg/b.py", "from . import a")
        r = self.scan()
        self.assertIn(["pkg/a.py", "pkg/b.py"], r["cycles"])
        self.assertEqual(r["counts"]["resolved"], 1)
        self.assertFalse(r["runtime_verified"])

    def test_python_relative_and_alias_binding(self):
        self.put(
            "pkg/a.py",
            'from importlib import import_module as load\nload(".b", "pkg")\n',
        )
        self.put("pkg/b.py")
        self.assertIn({"from": "pkg/a.py", "to": "pkg/b.py"}, self.scan()["edges"])

    def test_python_unknown_no_leak(self):
        self.put(
            "a.py",
            'import importlib\nimportlib.import_module(secret)\nimportlib.import_module("SECRET_NAME")\n',
        )
        r = self.scan()
        self.assertEqual(r["counts"]["nonliteral"], 1)
        self.assertEqual(r["counts"]["unresolved"], 1)
        self.assertNotIn("SECRET_NAME", json.dumps(r))

    def test_python_ambiguous(self):
        self.put("a.py", '__import__("b")')
        self.put("b.py")
        self.put("src/b.py")
        self.assertEqual(self.scan()["counts"]["ambiguous"], 1)

    def test_python_disabled(self):
        self.put("a.py", '__import__("b")')
        self.put("b.py")
        self.assertEqual(self.scan(python_dynamic=False)["counts"]["resolved"], 0)

    def test_python_no_execution(self):
        self.put("a.py", 'raise RuntimeError("never execute")\n__import__("b")')
        self.put("b.py")
        self.assertEqual(self.scan()["counts"]["resolved"], 1)

    def test_python_keywords_and_relative_builtin_not_guessed(self):
        self.put(
            "a.py",
            '__import__("b", level=1)\nimport importlib\nimportlib.import_module(name="b")',
        )
        self.put("b.py")
        self.assertEqual(self.scan()["counts"]["nonliteral"], 2)

    def test_js_missing_compiler(self):
        self.put("a.ts", 'import("./b")')
        self.assertEqual(self.scan()["js_status"], "compiler_not_configured")

    def test_max_files(self):
        self.put("a.py")
        self.put("b.py")
        with self.assertRaises(ValueError):
            self.scan(max_files=1)

    def test_symlink_config_refused(self):
        self.put("real.json", "{}")
        (self.root / "tsconfig.json").symlink_to("real.json")
        with self.assertRaises(ValueError):
            self.scan(tsconfig="tsconfig.json")


@unittest.skipUnless(TS, "trusted TypeScript compiler not configured")
class JSAdvancedTests(unittest.TestCase):
    setUp = AdvancedTests.setUp
    put = AdvancedTests.put

    def scan(self, **opts):
        return a.analyze(
            self.root, a.Config(enabled=True, typescript_module=TS, **opts)
        )

    def test_alias_and_dynamic_cycle(self):
        self.put("src/a.ts", 'import("@lib/b");')
        self.put("src/b.ts", 'export * from "@lib/a";')
        r = self.scan(aliases={"@lib/*": ["src/*"]})
        self.assertEqual(r["cycles"], [["src/a.ts", "src/b.ts"]])
        self.assertEqual(r["counts"]["resolved"], 2)

    def test_exact_and_longest_prefix(self):
        self.put("a.ts", 'import "@x/special"; import "@x/nested/b";')
        self.put("exact.ts")
        self.put("other/b.ts")
        self.put("generic/nested/b.ts")
        r = self.scan(
            aliases={
                "@x/*": ["generic/*"],
                "@x/special": ["exact.ts"],
                "@x/nested/*": ["other/*"],
            }
        )
        self.assertEqual(
            r["edges"],
            [{"from": "a.ts", "to": "exact.ts"}, {"from": "a.ts", "to": "other/b.ts"}],
        )

    def test_ordered_fallback(self):
        self.put("a.ts", 'import "@x/b"')
        self.put("src/b.ts")
        self.put("other/b.ts")
        self.assertEqual(
            self.scan(aliases={"@x/*": ["missing/*", "src/*", "other/*"]})["edges"],
            [{"from": "a.ts", "to": "src/b.ts"}],
        )

    def test_tsconfig_jsonc_relative(self):
        self.put(
            "app/tsconfig.json",
            '{//comment\n "compilerOptions":{"baseUrl":".","paths":{"@/*":["src/*"],},},}',
        )
        self.put("app/a.ts", 'import("@/b")')
        self.put("app/src/b.ts")
        self.assertEqual(
            self.scan(tsconfig="app/tsconfig.json")["edges"],
            [{"from": "app/a.ts", "to": "app/src/b.ts"}],
        )

    def test_tsconfig_symlink_with_compiler(self):
        self.put("real.json", "{}")
        (self.root / "tsconfig.json").symlink_to("real.json")
        with self.assertRaises(ValueError):
            self.scan(tsconfig="tsconfig.json")

    def test_tsconfig_outside_base(self):
        self.put("tsconfig.json", '{"compilerOptions":{"baseUrl":"../outside"}}')
        with self.assertRaises(ValueError):
            self.scan(tsconfig="tsconfig.json")

    def test_unsupported_extends(self):
        self.put("tsconfig.json", '{"extends":"secret-package"}')
        with self.assertRaises(ValueError):
            self.scan(tsconfig="tsconfig.json")

    def test_template_and_concat(self):
        self.put("a.ts", 'import(`./b`); import("./" + "c"); import(`./${x}`);')
        self.put("b.ts")
        self.put("c.ts")
        r = self.scan()
        self.assertEqual(r["counts"]["resolved"], 2)
        self.assertEqual(r["counts"]["nonliteral"], 1)

    def test_ambiguity_and_no_fallback(self):
        self.put("a.ts", 'import "@/b"')
        self.put("src/b.js")
        self.put("src/b.ts")
        self.put("fallback/b.ts")
        r = self.scan(aliases={"@/*": ["src/*", "fallback/*"]})
        self.assertEqual(r["counts"]["ambiguous"], 1)
        self.assertEqual(r["edges"], [])

    def test_alias_escape_refused(self):
        self.put("a.ts", 'import "@/../../outside"')
        r = self.scan(aliases={"@/*": ["src/*"]})
        self.assertEqual(r["counts"]["outside_root"], 1)

    def test_type_import_and_require(self):
        self.put("a.ts", 'type A = import("@/b").B; const x = require("@/b");')
        self.put("b.ts")
        self.assertEqual(self.scan(aliases={"@/*": ["*"]})["counts"]["resolved"], 2)

    def test_disabled_alias_and_dynamic(self):
        self.put("a.ts", 'import "@/b"; import("./b")')
        self.put("b.ts")
        r = self.scan(aliases={"@/*": ["*"]}, js_dynamic=False, resolve_aliases=False)
        self.assertEqual(r["counts"]["resolved"], 0)
        # V2.17 still includes its original relative literal edge.
        self.assertEqual(r["edges"], [{"from": "a.ts", "to": "b.ts"}])

    def test_js_extension_substitution_opt_in(self):
        self.put("a.ts", 'import "@/b.js"')
        self.put("b.ts")
        self.assertEqual(self.scan(aliases={"@/*": ["*"]})["counts"]["unresolved"], 1)
        self.assertEqual(
            self.scan(aliases={"@/*": ["*"]}, extension_substitution=True)["counts"][
                "resolved"
            ],
            1,
        )

    def test_parse_error(self):
        self.put("a.ts", "const =")
        self.assertEqual(self.scan()["parse_errors"], ["a.ts"])

    def test_invalid_config_without_executing(self):
        self.put("tsconfig.json", 'throw new Error("bad")')
        with self.assertRaises(ValueError):
            self.scan(tsconfig="tsconfig.json")

    def test_compiler_inside_root_refused(self):
        compiler = self.put("compiler.cjs", 'throw new Error("never")')
        with self.assertRaises(ValueError):
            a.analyze(
                self.root, a.Config(enabled=True, typescript_module=str(compiler))
            )


if __name__ == "__main__":
    unittest.main()
