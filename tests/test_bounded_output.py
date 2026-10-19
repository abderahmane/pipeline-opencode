import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from opencode_pipeline import agent_runner, bounded_log, opencode_runner


@pytest.mark.parametrize("name,value", [
    ("OPENCODE_LOG_MAX_BYTES", "0"), ("OPENCODE_LOG_MAX_BYTES", "junk"),
    ("OPENCODE_LOG_MAX_BYTES", str(65 * 1024 * 1024)),
    ("OPENCODE_RETURN_MAX_BYTES", "0"), ("OPENCODE_RETURN_MAX_BYTES", "junk"),
    ("OPENCODE_RETURN_MAX_BYTES", str(5 * 1024 * 1024)),
])
def test_invalid_limit_rejected_before_execution(monkeypatch, tmp_path, name, value):
    monkeypatch.setenv(name, value)
    with patch.object(opencode_runner, "_run_ai") as ai:
        with pytest.raises(ValueError):
            opencode_runner.run_task(tmp_path, "p", "m", 10, tmp_path / "l.log")
        ai.assert_not_called()


def small_limits(monkeypatch):
    monkeypatch.setenv("OPENCODE_LOG_MAX_BYTES", "4096")
    monkeypatch.setenv("OPENCODE_RETURN_MAX_BYTES", "1024")
    monkeypatch.delenv("AGENT_RUNNER_URL", raising=False)


def test_return_limit_cannot_exceed_storage(monkeypatch):
    monkeypatch.setenv("OPENCODE_LOG_MAX_BYTES", "1024")
    monkeypatch.setenv("OPENCODE_RETURN_MAX_BYTES", "2048")
    with pytest.raises(ValueError):
        bounded_log.output_limits()


def test_huge_mock_output_capped_and_success_refused(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    calls = []
    def fake(cmd, **kw):
        calls.append(cmd)
        kw["stdout"].write("é" * 100000)
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    path = tmp_path / "l.log"
    code, out = opencode_runner.run_task(tmp_path, "p", "m", 10, path, max_tries=3)
    assert code == 122 and len(calls) == 1
    assert path.stat().st_size <= 4096
    assert b"OUTPUT_LIMIT" in path.read_bytes()
    assert "OUTPUT_LIMIT" in out
    assert len(out.encode()) < 1400


def test_return_is_bounded_tail_with_notice_not_full_read(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    def fake(cmd, **kw):
        kw["stdout"].write("A" * 2000 + "fin é")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    with patch.object(Path, "read_text", side_effect=AssertionError("unbounded read")):
        code, out = opencode_runner.run_task(tmp_path, "p", "m", 10, tmp_path / "l.log")
    assert code == 0 and out.endswith("fin é")
    assert out.startswith(bounded_log.TAIL_MARKER)
    assert out.count("A") < 1100


def test_retries_share_one_byte_budget(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    attempts = []
    def fake(cmd, **kw):
        attempts.append(1)
        kw["stdout"].write("x" * 2500)
        return subprocess.CompletedProcess(cmd, 1)
    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    path = tmp_path / "l.log"
    code, _ = opencode_runner.run_task(tmp_path, "p", "m", 10, path, max_tries=5, retry_wait=0)
    assert code == 122 and len(attempts) == 2
    assert path.stat().st_size <= 4096


def test_remote_truncation_flag_prevents_ecc_success(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    def fake(cmd, **kw):
        kw["stdout"].write("SAFE")
        proc = subprocess.CompletedProcess(cmd, 0)
        proc.output_truncated = True
        return proc
    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    code, out = opencode_runner.run_task(tmp_path, "p", "m", 10, tmp_path / "l.log")
    assert code == 122 and "sortie distante tronquée" in out


def test_remote_preserves_truncation_metadata(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "_request", lambda *a: {
        "returncode": 0, "stdout": "SAFE", "stderr": "", "stdout_truncated": True})
    result = agent_runner.run_remote(["opencode"], cwd=tmp_path, capture_output=True, text=True)
    assert result.output_truncated and result.stdout == "SAFE"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_no_write_to_special_or_linked_file(tmp_path, kind):
    victim = tmp_path / "victim"
    victim.write_text("protected")
    path = tmp_path / "log"
    if kind == "symlink":
        path.symlink_to(victim)
    elif kind == "hardlink":
        os.link(victim, path)
    else:
        os.mkfifo(path)
    with pytest.raises(OSError):
        with bounded_log.BoundedLog(path, 4096, append=False):
            pass
    assert victim.read_text() == "protected"


def test_tail_sparse_gigabyte_reads_only_window(tmp_path):
    path = tmp_path / "sparse.log"
    with path.open("wb") as f:
        f.seek(1024 * 1024 * 1024)
        f.write("dernier é".encode())
    text = bounded_log.read_tail(path, 256)
    assert text.endswith("dernier é") and len(text) < 400


def test_tail_utf8_boundary_valid(tmp_path):
    path = tmp_path / "l.log"
    path.write_text("éééé")
    assert bounded_log.read_tail(path, 3).endswith("é")
    assert "\ufffd" not in bounded_log.read_tail(path, 3)


def test_actual_child_pipe_drain_disk_and_memory_bounded(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    monkeypatch.setenv("PIPELINE_KILL_ESCAPED", "false")
    original = opencode_runner.run_in_process_group
    def real(cmd, **kw):
        return original([sys.executable, "-c", "import os;os.write(1,b'x'*1000000);os.write(1,b'end')"], **kw)
    monkeypatch.setattr(opencode_runner, "run_in_process_group", real)
    start = time.monotonic()
    path = tmp_path / "l.log"
    code, out = opencode_runner.run_task(tmp_path, "p", "m", 10, path)
    assert code == 122 and path.stat().st_size <= 4096
    assert "OUTPUT_LIMIT" in out and time.monotonic() - start < 5


def test_actual_timeout_keeps_bounded_partial_output(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    monkeypatch.setenv("PIPELINE_KILL_ESCAPED", "false")
    original = opencode_runner.run_in_process_group
    def real(cmd, **kw):
        return original([sys.executable, "-c", "import os,time;os.write(1,b'partial');time.sleep(5)"], **kw)
    monkeypatch.setattr(opencode_runner, "run_in_process_group", real)
    code, out = opencode_runner.run_task(tmp_path, "p", "m", 0.15, tmp_path / "l.log")
    assert code == 124 and "partial" in out and "TIMEOUT" in out


def test_drain_failure_refuses_success_and_no_fd_leak(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    before = len(os.listdir("/proc/self/fd"))
    def fake(cmd, **kw):
        kw["stdout"].error = OSError("disk full")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    code, _ = opencode_runner.run_task(tmp_path, "p", "m", 10, tmp_path / "l.log")
    assert code == 126
    assert len(os.listdir("/proc/self/fd")) <= before + 1


def test_parallel_sinks_independent_limits(tmp_path):
    def capture(i):
        path = tmp_path / f"{i}.log"
        with bounded_log.BoundedLog(path, 4096, append=False) as sink:
            sink.write("x" * (20000 if i % 2 else 30))
        return path.stat().st_size, sink.overflow
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(capture, range(20)))
    assert all(size <= 4096 for size, _ in results)
    assert [over for _, over in results] == [bool(i % 2) for i in range(20)]

def test_remote_response_reads_only_fixed_chunks(monkeypatch):
    import io
    calls = []
    class Body(io.BytesIO):
        def read(self, size=-1):
            calls.append(size)
            return super().read(size)
    body = Body(b"x" * 150000)
    assert agent_runner._bounded_response(body) == b"x" * 150000
    assert all(0 < n <= 65536 for n in calls)


def test_remote_response_oversize_refused(monkeypatch):
    import io
    monkeypatch.setattr(agent_runner, "MAX_RESPONSE_BYTES", 1024)
    with pytest.raises(OSError, match="au-delà"):
        agent_runner._bounded_response(io.BytesIO(b"x" * 1025))


def test_command_partial_verdict_never_accepted(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    def fake(cmd, **kw):
        kw["stdout"].write("x" * 1500 + "SAFE")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(opencode_runner, "_run_ai", fake)
    code, out = opencode_runner.run_task(tmp_path, "p", "m", 10, tmp_path / "l.log", command="security")
    assert code == 122 and out.endswith("SAFE") and out.startswith(bounded_log.TAIL_MARKER)


def test_pipe_exception_closes_all_handles(monkeypatch, tmp_path):
    small_limits(monkeypatch)
    before = len(os.listdir("/proc/self/fd"))
    with patch.object(opencode_runner, "_run_ai", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            opencode_runner.run_task(tmp_path, "p", "m", 10, tmp_path / "l.log")
    assert len(os.listdir("/proc/self/fd")) <= before + 1
