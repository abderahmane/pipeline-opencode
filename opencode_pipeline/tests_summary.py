"""Résumé chiffré (réussis / échoués / ignorés) d'une sortie de tests, pour la note GitLab.

Jest, Vitest, Karma (Angular), Maven Surefire et `node --test`. Renvoie None si aucun format n'est reconnu :
la note garde alors seulement l'extrait de sortie. Ne lève jamais d'exception."""
from __future__ import annotations

import re

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_JEST = re.compile(r"^\s*Tests:\s+(.+)$", re.MULTILINE)
_VITEST = re.compile(r"^\s*Tests\s{2,}(.+?)\s*\((\d+)\)\s*$", re.MULTILINE)
_KARMA = re.compile(r"Executed (\d+) of (\d+)([^\r\n]*)")
_SUREFIRE = re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)(?:, Skipped: (\d+))?([^\r\n]*)")
_NODE_TEST = re.compile(r"^# (tests|pass|fail|skipped|cancelled|todo) (\d+)\s*$", re.MULTILINE)


def _jest(text: str) -> dict[str, int] | None:
    found = _JEST.findall(text)
    if not found:
        return None
    items = {name: int(n) for n, name in re.findall(r"(\d+)\s+(failed|skipped|todo|passed|total)", found[-1])}
    if not items:
        return None
    passed, failed = items.get("passed", 0), items.get("failed", 0)
    skipped = items.get("skipped", 0) + items.get("todo", 0)
    return {"total": items.get("total", passed + failed + skipped), "passed": passed, "failed": failed, "skipped": skipped}


def _vitest(text: str) -> dict[str, int] | None:
    found = _VITEST.findall(text)
    if not found:
        return None
    body, total = found[-1]
    items = {name: int(n) for n, name in re.findall(r"(\d+)\s+(failed|passed|skipped|todo)", body)}
    if not items:
        return None
    return {"total": int(total), "passed": items.get("passed", 0), "failed": items.get("failed", 0),
            "skipped": items.get("skipped", 0) + items.get("todo", 0)}


def _karma(text: str) -> dict[str, int] | None:
    found = _KARMA.findall(text)
    if not found:
        return None
    executed, total, rest = int(found[-1][0]), int(found[-1][1]), found[-1][2]
    failed = re.search(r"(\d+) FAILED", rest)
    skipped = re.search(r"skipped (\d+)", rest)
    failed_n = int(failed.group(1)) if failed else 0
    return {"total": total, "passed": max(executed - failed_n, 0), "failed": failed_n,
            "skipped": int(skipped.group(1)) if skipped else 0}


def _surefire(text: str) -> dict[str, int] | None:
    total = failed = skipped = 0
    seen = False
    for run, failures, errors, skips, rest in _SUREFIRE.findall(text):
        if "Time elapsed" in rest:   # ligne d'une classe : le total du module est sur la ligne sans « Time elapsed »
            continue
        seen = True
        total += int(run)
        failed += int(failures) + int(errors)
        skipped += int(skips or 0)
    if not seen:
        return None
    return {"total": total, "passed": max(total - failed - skipped, 0), "failed": failed, "skipped": skipped}


def _node_test(text: str) -> dict[str, int] | None:
    values = {name: int(n) for name, n in _NODE_TEST.findall(text)}
    if "tests" not in values:
        return None
    return {"total": values["tests"], "passed": values.get("pass", 0), "failed": values.get("fail", 0),
            "skipped": values.get("skipped", 0) + values.get("todo", 0) + values.get("cancelled", 0)}


def summarize_tests(text: str) -> str | None:
    """Ex. « 🧪 12 test(s) : ✅ 10 réussi(s), ❌ 1 échoué(s), ⏭️ 1 ignoré(s) », ou None."""
    if not text:
        return None
    clean = _ANSI.sub("", text)
    for parser in (_jest, _vitest, _karma, _surefire, _node_test):
        try:
            counts = parser(clean)
        except (ValueError, TypeError):
            counts = None
        if counts:
            return (f"🧪 {counts['total']} test(s) : ✅ {counts['passed']} réussi(s), "
                    f"❌ {counts['failed']} échoué(s), ⏭️ {counts['skipped']} ignoré(s)")
    return None
