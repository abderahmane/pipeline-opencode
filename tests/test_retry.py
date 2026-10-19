"""Tests de opencode_pipeline.retry."""
from __future__ import annotations

import pytest

from opencode_pipeline.retry import retry


def test_retry_succeeds_after_exceptions():
    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("boom")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3


def test_retry_raises_after_exhausting_attempts():
    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0)
    def always_fails():
        calls["n"] += 1
        raise ValueError("toujours en échec")

    with pytest.raises(ValueError):
        always_fails()
    assert calls["n"] == 3


def test_retry_on_cmdresult_like_object():
    class FakeResult:
        def __init__(self, ok):
            self.ok = ok

    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0)
    def flaky_cmd():
        calls["n"] += 1
        return FakeResult(ok=calls["n"] >= 2)

    result = flaky_cmd()
    assert result.ok is True
    assert calls["n"] == 2


def test_retry_succeeds_first_try_without_retrying():
    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0)
    def works_immediately():
        calls["n"] += 1
        return "ok"

    assert works_immediately() == "ok"
    assert calls["n"] == 1


def test_retry_on_predicate_raises_non_retryable_exception_immediately():
    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0, retry_on=lambda e: isinstance(e, ConnectionError))
    def fails():
        calls["n"] += 1
        raise ValueError("définitif")

    with pytest.raises(ValueError):
        fails()
    assert calls["n"] == 1


def test_retry_on_predicate_retries_accepted_exceptions():
    calls = {"n": 0}

    @retry(max_tries=3, wait_seconds=0, retry_on=lambda e: isinstance(e, ConnectionError))
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("réseau")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3
