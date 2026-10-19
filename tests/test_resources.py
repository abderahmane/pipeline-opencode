"""Tests de opencode_pipeline.resources (OOM et pic mémoire)."""
from __future__ import annotations

import pytest

from opencode_pipeline.git_ops import CmdResult
from opencode_pipeline.resources import (
    format_bytes,
    memory_failure_reason,
    memory_summary_line,
    read_memory_limit,
    read_memory_peak,
)


@pytest.mark.parametrize("code", [137, -9])
def test_sigkill_exit_codes_are_reported_as_oom(code):
    assert "SIGKILL" in memory_failure_reason(CmdResult(code, "", ""))


@pytest.mark.parametrize("text,word", [
    ("FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory", "Node"),
    ("Exception in thread \"main\" java.lang.OutOfMemoryError: Java heap space", "JVM"),
    ("The forked VM terminated without properly saying goodbye. VM crash or System.exit called?", "Surefire"),
    ("npm ERR! signal SIGKILL", "npm"),
    ("ChromeHeadless 120.0 (Linux) crashed.", "Chromium"),
])
def test_memory_messages_are_detected(text, word):
    reason = memory_failure_reason(CmdResult(1, "", text))
    assert reason and word in reason


def test_ordinary_test_failure_is_not_oom():
    assert memory_failure_reason(CmdResult(1, "1 failing", "AssertionError: expected 2 to equal 3")) is None


def test_pipeline_timeout_is_not_oom():
    assert memory_failure_reason(CmdResult(124, "", "npm ERR! signal SIGKILL\n[timeout dépassé]")) is None


def test_success_is_never_oom():
    assert memory_failure_reason(CmdResult(0, "JavaScript heap out of memory", "")) is None


def test_reads_cgroup_v2(tmp_path):
    (tmp_path / "memory.peak").write_text("2147483648\n")
    (tmp_path / "memory.max").write_text("2684354560\n")
    assert read_memory_peak(tmp_path) == 2147483648
    assert read_memory_limit(tmp_path) == 2684354560


def test_reads_cgroup_v1_and_treats_huge_limit_as_unlimited(tmp_path):
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "memory.max_usage_in_bytes").write_text("1048576")
    (tmp_path / "memory" / "memory.limit_in_bytes").write_text("9223372036854771712")
    assert read_memory_peak(tmp_path) == 1048576
    assert read_memory_limit(tmp_path) is None


def test_missing_or_unreadable_cgroup_files_give_none(tmp_path):
    assert read_memory_peak(tmp_path) is None and read_memory_limit(tmp_path) is None
    (tmp_path / "memory.peak").write_text("abc")
    (tmp_path / "memory.max").write_text("max")
    assert read_memory_peak(tmp_path) is None and read_memory_limit(tmp_path) is None


def test_format_bytes():
    assert format_bytes(2684354560) == "2.5 Go"
    assert format_bytes(512 * 1024 ** 2) == "512 Mo"
    assert format_bytes(2048) == "2 Ko"


def test_summary_line_warns_only_near_the_limit(tmp_path):
    assert memory_summary_line(tmp_path) is None
    (tmp_path / "memory.peak").write_text(str(2400 * 1024 ** 2))
    assert "pas de limite" in memory_summary_line(tmp_path)
    (tmp_path / "memory.max").write_text(str(2560 * 1024 ** 2))
    assert "⚠️" in memory_summary_line(tmp_path)
    (tmp_path / "memory.peak").write_text(str(1024 ** 3))
    line = memory_summary_line(tmp_path)
    assert "1.0 Go / 2.5 Go" in line and "⚠️" not in line
