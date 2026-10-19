"""Tests de opencode_pipeline.timeutil."""
from __future__ import annotations

import datetime as dt

import pytest

from opencode_pipeline.timeutil import parse_utc

UTC = dt.UTC


def test_parse_utc_aware_is_converted_to_utc():
    assert parse_utc("2026-10-06T12:00:00+02:00") == dt.datetime(2026, 10, 6, 10, 0, tzinfo=UTC)


def test_parse_utc_accepts_z_suffix():
    assert parse_utc("2026-10-06T12:00:00Z") == dt.datetime(2026, 10, 6, 12, 0, tzinfo=UTC)


def test_parse_utc_naive_is_read_as_utc_and_is_comparable():
    parsed = parse_utc("2026-10-06T12:00:00.123456")
    assert parsed == dt.datetime(2026, 10, 6, 12, 0, 0, 123456, tzinfo=UTC)
    assert parsed < dt.datetime(2026, 10, 7, tzinfo=UTC)  # plus de TypeError naive/aware


@pytest.mark.parametrize("value", [None, "", "   ", "pas une date", "2026-13-45", 12345, b"2026-10-06"])
def test_parse_utc_invalid_returns_none(value):
    assert parse_utc(value) is None
