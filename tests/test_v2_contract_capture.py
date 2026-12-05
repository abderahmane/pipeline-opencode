import json
import os
import sys

import pytest

from scripts import v2_contract_capture as capture


def test_redaction_preserves_contract_and_paths():
    data = {"Authorization": "real-secret", "settings": {"apiKey": "real-secret",
            "baseURL": "http://127.0.0.1:1234/v1"}, "tokens": {"input": 4},
            "path": "/tmp/run/repo", "text": "Bearer real-secret", "id": "session-1",
            "env": ["PIPELINE_V2_GATEWAY_TOKEN"], "marker": capture.wire.TOKEN}
    result = capture.redact(data, "/tmp/run")
    assert "real-secret" not in json.dumps(result)
    assert capture.wire.TOKEN not in json.dumps(result)
    assert result["path"] == "<run-root>/repo"
    assert result["tokens"] == {"input": 4}
    assert result["settings"]["baseURL"] == data["settings"]["baseURL"]
    assert result["env"] == data["env"]
    assert result["id"] == "session-1"


@pytest.mark.parametrize("listing", [None, [], {"data": [{}]}, {"data": [{"id": "../a"}]},
                                      {"data": [{"id": "a"}, {"id": "a"}]},
                                      {"data": [{"id": str(i)} for i in range(9)]}])
def test_reject_bad_session_ids(listing):
    with pytest.raises(ValueError):
        capture.session_ids(listing)


def test_session_ids_preserve_order():
    assert capture.session_ids({"data": [{"id": "b"}, {"id": "a"}]}) == ["b", "a"]


def test_execute_exact_bytes(tmp_path):
    code, raw = capture.execute([sys.executable, "-c", "print('hello')"], tmp_path, os.environ)
    assert (code, raw) == (0, b"hello\n")


def test_execute_rejects_oversize(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "MAX_CAPTURE", 4)
    with pytest.raises(ValueError, match="output-too-large"):
        capture.execute([sys.executable, "-c", "print('hello')"], tmp_path, os.environ)


def test_capture_json_failure_is_not_a_success(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "execute", lambda *args: (0, b"not json"))
    records = {}
    assert capture.capture_json([], tmp_path, {}, records, "x", str(tmp_path)) is None
    assert records["x"]["ok"] is False


def test_recording_fixture_keeps_header_names_not_values():
    import urllib.request

    delegation = capture.RecordingDelegation("tdd", "")
    with capture.recording_fixture(delegation) as server:
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions",
                                     data=b'{"model":"orchestrator","messages":[],"stream":false}',
                                     headers={"Authorization": "Bearer " + capture.wire.TOKEN,
                                              "X-Synthetic": "synthetic-header-value"})
        with urllib.request.urlopen(req, timeout=3) as response:
            assert response.status == 200
        assert "authorization" in server.headers_seen[0]["names"]
        assert "x-synthetic" in server.headers_seen[0]["names"]
        assert "synthetic-header-value" not in json.dumps(server.headers_seen)
        assert delegation.bodies[0]["keys"] == ["messages", "model", "stream"]


def test_capture_success_does_not_ignore_failed_delegation():
    configs = [{"observations": {"config": {"ok": True}}} for _ in range(8)]
    runs = [{"observations": {"run": {"ok": True}}, "requests": [1], "fixture_errors": [],
             "session_count": 2, "delegation": {"call_issued": True, "child_requests": 1,
             "correlated_tool_result": False, "correlated_async_notification": True}}
            for _ in range(2)]
    assert capture.capture_success(configs, runs)
    runs[1]["delegation"]["correlated_async_notification"] = False
    assert not capture.capture_success(configs, runs)


def test_capture_refuses_nonpilot(monkeypatch, capsys):
    monkeypatch.setattr(capture.os, "geteuid", lambda: 0)
    assert capture.main() == 1
    assert "refused" in json.loads(capsys.readouterr().out)
