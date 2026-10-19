import fcntl
import json
import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from opencode_pipeline import history
from opencode_pipeline.config import Config


def test_byte_limit_preserves_newest_valid_records(config):
    config.history_max_records = 0
    config.history_max_bytes = 1100
    config.history_record_max_bytes = 1024
    for i in range(10):
        history.append_record(config, {"run_id": str(i), "text": "é" * 120})
    records = history.read_records(config)
    assert config.history_file.stat().st_size <= 1100
    assert records[-1]["run_id"] == "9"
    assert len(records) < 10


def test_zero_count_limit_does_not_disable_byte_limit(config):
    config.history_max_records = -1
    config.history_max_bytes = 1024
    config.history_record_max_bytes = 512
    for i in range(20):
        history.append_record(config, {"run_id": str(i), "text": "x" * 200})
    assert len(history.read_records(config)) < 20
    assert config.history_file.stat().st_size <= 1024


def test_oversized_record_never_fragments_or_changes_existing(config, caplog):
    history.append_record(config, {"run_id": "first"})
    previous = config.history_file.read_bytes()
    config.history_record_max_bytes = 256
    history.append_record(config, {"run_id": "huge", "text": "x" * 400})
    assert config.history_file.read_bytes() == previous
    assert "trop volumineux" in caplog.text


def test_old_oversized_lines_drained_then_compacted(config):
    config.history_file.parent.mkdir(exist_ok=True)
    config.history_file.write_bytes(b"x" * (2 * 1024 * 1024) + b"\n" + b'{"run_id":"old"}\n')
    history.append_record(config, {"run_id": "new"})
    assert [r["run_id"] for r in history.read_records(config)] == ["old", "new"]
    assert config.history_file.stat().st_size < 1024


def test_invalid_utf8_and_nonobject_ignored(config):
    config.history_file.parent.mkdir(exist_ok=True)
    config.history_file.write_bytes(b"\xff\n[]\n42\nnull\nbad\n" + b'{"run_id":"ok"}\n')
    assert history.read_records(config) == [{"run_id": "ok"}]


def test_atomic_replace_readers_keep_old_complete_file(config):
    config.history_max_records = 1
    history.append_record(config, {"run_id": "old"})
    with open(config.history_file, "rb") as held:
        old_inode = os.fstat(held.fileno()).st_ino
        history.append_record(config, {"run_id": "new"})
        assert config.history_file.stat().st_ino != old_inode
        old = [json.loads(line) for line in held if line.strip()]
        assert old[0]["run_id"] == "old"
    assert history.read_records(config) == [{"run_id": "new"}]
    assert config.history_file.stat().st_mode & 0o777 == 0o600
    assert not list(config.history_file.parent.glob(".history-*"))


def test_compaction_failure_preserves_original_and_cleans_temp(config, caplog):
    config.history_max_records = 1
    history.append_record(config, {"run_id": "old"})
    with patch.object(history.os, "replace", side_effect=OSError("failure")):
        history.append_record(config, {"run_id": "new"})
    assert len(history.read_records(config)) == 2
    assert not list(config.history_file.parent.glob(".history-*"))
    assert "compacter" in caplog.text


def test_concurrent_locked_run_records_not_lost(config):
    config.history_max_records = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: history.append_record(config, {"run_id": str(i)}), range(50)))
    records = history.read_records(config)
    assert len(records) == 50
    assert len({r["run_id"] for r in records}) == 50


def test_busy_history_lock_bounded_abandon(config, caplog):
    config.history_file.parent.mkdir(exist_ok=True)
    path = config.history_file.with_name(config.history_file.name + ".lock")
    with open(path, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with patch.object(history.time, "monotonic", side_effect=[0, 3]):
            history.append_record(config, {"run_id": "skip"})
    assert not config.history_file.exists()
    assert "occupé" in caplog.text


def test_history_and_lock_symlink_refused(config, tmp_path):
    target = tmp_path / "secret"
    target.write_text("protected")
    config.history_file.parent.mkdir(exist_ok=True)
    config.history_file.symlink_to(target)
    history.append_record(config, {"run_id": "never"})
    assert target.read_text() == "protected"
    config.history_file.unlink()
    lock = config.history_file.with_name(config.history_file.name + ".lock")
    lock.unlink()
    lock.symlink_to(target)
    history.append_record(config, {"run_id": "never"})
    assert target.read_text() == "protected"


def test_old_final_line_without_newline_is_not_concatenated(config):
    config.history_file.parent.mkdir(exist_ok=True)
    config.history_file.write_text('{"run_id":"old"}')
    history.append_record(config, {"run_id": "new"})
    assert [r["run_id"] for r in history.read_records(config)] == ["old", "new"]


@pytest.mark.parametrize("total,record", [(0,256),(-1,256),(67108865,512),(1024,0),(1024,255),(1024,1025),(8388608,1048577)])
def test_invalid_limits_rejected(total, record):
    with pytest.raises(ValueError):
        Config(history_max_bytes=total, history_record_max_bytes=record)


def test_configurable_limits_from_env(monkeypatch):
    monkeypatch.setenv("HISTORY_MAX_BYTES", "4194304")
    monkeypatch.setenv("HISTORY_RECORD_MAX_BYTES", "131072")
    config = Config()
    assert config.history_max_bytes == 4194304
    assert config.history_record_max_bytes == 131072


def test_limit_reads_newest_records(config):
    for i in range(30):
        history.append_record(config, {"run_id": str(i)})
    assert [r["run_id"] for r in history.read_records(config, 3)] == ["27", "28", "29"]
