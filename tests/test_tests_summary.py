"""Résumé chiffré des sorties de tests (note GitLab « Test <repo> »)."""
from __future__ import annotations

from opencode_pipeline.tests_summary import summarize_tests

OK = "🧪 {t} test(s) : ✅ {p} réussi(s), ❌ {f} échoué(s), ⏭️ {s} ignoré(s)"


def _line(t, p, f, s):
    return OK.format(t=t, p=p, f=f, s=s)


def test_jest_all_passing_and_npm_banner_on_stdout():
    out = "\n> todo-backend@1.0.0 test\n> jest\n\nTest Suites: 2 passed, 2 total\nTests:       12 passed, 12 total\nTime: 1.2 s\n"
    assert summarize_tests(out) == _line(12, 12, 0, 0)


def test_jest_with_failures_and_skips_in_any_order():
    assert summarize_tests("Tests:       2 skipped, 1 failed, 9 passed, 12 total") == _line(12, 9, 1, 2)
    assert summarize_tests("Tests:       1 todo, 3 passed, 4 total") == _line(4, 3, 0, 1)


def test_jest_with_ansi_colors():
    out = "\x1b[1mTests:\x1b[22m       \x1b[31m1 failed\x1b[39m, \x1b[32m11 passed\x1b[39m, 12 total"
    assert summarize_tests(out) == _line(12, 11, 1, 0)


def test_vitest():
    assert summarize_tests(" Tests  1 failed | 9 passed | 2 skipped (12)") == _line(12, 9, 1, 2)
    assert summarize_tests("      Tests  12 passed (12)") == _line(12, 12, 0, 0)


def test_karma_keeps_the_last_progress_line():
    out = "Chrome Headless: Executed 3 of 12\rChrome Headless: Executed 12 of 12 SUCCESS (0.5 secs / 0.4 secs)\n"
    assert summarize_tests(out) == _line(12, 12, 0, 0)
    assert summarize_tests("Executed 12 of 12 (2 FAILED) (0.5 secs / 0.4 secs)") == _line(12, 10, 2, 0)
    assert summarize_tests("Executed 11 of 12 (skipped 1) SUCCESS (0.4 secs / 0.3 secs)") == _line(12, 11, 0, 1)


def test_surefire_ignores_per_class_lines_and_sums_modules():
    out = (
        "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.1 s - in com.x.ATest\n"
        "[INFO] Tests run: 5, Failures: 1, Errors: 1, Skipped: 1\n"
        "[INFO] Tests run: 2, Failures: 0, Errors: 0, Skipped: 0\n"
    )
    assert summarize_tests(out) == _line(7, 4, 2, 1)


def test_node_test_runner():
    out = "# tests 141\n# suites 0\n# pass 140\n# fail 1\n# cancelled 0\n# skipped 0\n# todo 0\n"
    assert summarize_tests(out) == _line(141, 140, 1, 0)


def test_unknown_or_empty_output_gives_no_summary():
    assert summarize_tests("") is None
    assert summarize_tests("> todo@1.0.0 test\n> echo hello\nhello\n") is None
    assert summarize_tests("Tests: pas de chiffres") is None
