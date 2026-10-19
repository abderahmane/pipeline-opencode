"""Valeurs connues coupées entre blocs, storage/transport et notifications."""
from __future__ import annotations

import io
import logging
import os
import random
import subprocess
import sys
from unittest.mock import Mock

import pytest

from opencode_pipeline import (
    agent_server,
    bounded_log,
    git_ops,
    logging_setup,
    tests_runner,
)
from opencode_pipeline.gitlab_client import GitLabClient
from opencode_pipeline.output_redaction import (
    SecretLogFilter,
    SecretStream,
    known_values,
    redact_known,
)
from opencode_pipeline.telegram_client import TelegramClient

SECRET = "fixture-[TOKEN]-é-987654321"


@pytest.mark.parametrize("cut", range(1, len(SECRET.encode())))
def test_every_byte_boundary_utf8(cut):
    value = SECRET.encode()
    stream = SecretStream({"OPENAI_API_KEY": SECRET})
    first = stream.feed(b"before:" + value[:cut])
    second = stream.feed(value[cut:] + b":after")
    result = first + second + stream.finish()
    assert result == b"before:***:after"
    assert SECRET.encode() not in result
    assert len(stream.pending) == 0


def test_random_partitions_preserve_nonsecret_data():
    rng = random.Random(42)
    raw = (b"\xff\x00prefix " + SECRET.encode() + b" suffix ")*200
    expected = raw.replace(SECRET.encode(), b"***")
    for _ in range(20):
        stream = SecretStream({"CUSTOM_PASSWORD": SECRET})
        output = []
        offset = 0
        while offset < len(raw):
            size = rng.randint(1, 100)
            output.append(stream.feed(raw[offset:offset + size]))
            offset += size
            assert len(stream.pending) <= len(SECRET.encode()) - 1
        assert b"".join(output) + stream.finish() == expected


def test_longest_value_regex_metacharacters_overlap():
    env = {"ONE_SECRET": "abc[]$xyz-secret", "TWO_TOKEN": "abc[]$xyz",
           "THREE_API_KEY": "abc[]$xyz-secret-long"}
    stream = SecretStream(env)
    raw = b"abc[]$xyz-secret-long abc[]$xyz-secret abc[]$xyz"
    assert stream.feed(raw, final=True) == b"*** *** ***"


def test_snapshot_kept_after_environment_changed(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", SECRET)
    stream = SecretStream()
    monkeypatch.setenv("GITLAB_TOKEN", "different-known-token")
    assert stream.feed(SECRET.encode(), final=True) == b"***"


def test_limits_short_values_and_nonsecret_controls():
    assert known_values({"MAX_TOKENS": "1234567890", "SECRET_SCAN_ENABLED": "true",
                         "SHORT_PASSWORD": "abc", "MODEL": SECRET}) == ()
    with pytest.raises(ValueError, match="taille"):
        known_values({"OPENAI_API_KEY": "x" * 65537})
    with pytest.raises(ValueError, match="valeurs"):
        known_values({f"KEY_{n}_SECRET": str(n)*10 for n in range(257)})


def test_filtered_before_log_observable_by_reader(tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", SECRET)
    path = tmp_path / "safe.log"
    value = SECRET.encode()
    with bounded_log.BoundedLog(path, 10000, append=False) as sink:
        sink.write("prefix " + SECRET[:9])
        # No prefix of a pending secret has been flushed to the log.
        assert value[:9] not in path.read_bytes()
        sink.write(SECRET[9:] + " done")
        assert value not in path.read_bytes()
    assert path.read_text() == "prefix *** done"


def test_real_process_bytewise_output_and_utf8(tmp_path, monkeypatch):
    monkeypatch.setenv("CUSTOM_SECRET", SECRET)
    path = tmp_path / "pipe.log"
    code = "import os,sys,time;[os.write(1,bytes([b])) for b in sys.argv[1].encode()]"
    with bounded_log.BoundedLog(path, 10000, append=False) as sink:
        subprocess.run([sys.executable, "-c", code, SECRET], stdout=sink, check=True)
    assert path.read_bytes() == b"***"


def test_end_without_newline_flushes_pending_and_no_values_preserves_bytes(tmp_path):
    path = tmp_path / "final.log"
    with bounded_log.BoundedLog(path, 10000, append=False, secret_env={"CUSTOM_SECRET": SECRET}) as sink:
        sink.write("last " + SECRET)
    assert path.read_text() == "last ***"
    stream = SecretStream({})
    assert stream.feed(b"\xffbinary\x00", final=True) == b"\xffbinary\x00"


def test_masking_does_not_bypass_raw_output_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("CUSTOM_SECRET", SECRET)
    path = tmp_path / "limited.log"
    with bounded_log.BoundedLog(path, 1024, append=False) as sink:
        sink.write(SECRET * 1000)
    assert sink.overflow and path.stat().st_size <= 1024
    assert SECRET.encode() not in path.read_bytes()
    assert b"OUTPUT_LIMIT" in path.read_bytes()


def test_agent_masks_before_tail_window(monkeypatch):
    monkeypatch.setenv("AGENT_RUNNER_TOKEN", SECRET)
    monkeypatch.setattr(agent_server, "MAX_OUTPUT", 16)
    capture = agent_server._OutputTail()
    raw = ("x"*100 + SECRET + "end").encode()
    os.write(capture.write_fd, raw)
    capture.finish()
    assert capture.text().endswith("***end")
    assert SECRET[-10:] not in capture.text()
    assert capture.total == len(raw)


def test_remote_per_command_secret_never_returned(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_server, "MAX_OUTPUT", 100)
    def fake(cmd, **kw):
        for b in SECRET.encode():
            os.write(kw["stdout"], bytes([b]))
        os.write(kw["stderr"], SECRET.encode())
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(agent_server, "run_in_process_group", fake)
    result = agent_server.execute(["node"], tmp_path, 1, {"CUSTOM_API_KEY": SECRET}, False)
    assert result["stdout"] == result["stderr"] == "***"


@pytest.mark.parametrize("kind", ["text", "json"])
def test_handler_masks_formatted_traceback_and_json(monkeypatch, capsys, kind):
    monkeypatch.setenv("LOG_FORMAT", kind)
    monkeypatch.setenv("GITLAB_TOKEN", SECRET)
    logging_setup.configure_logging()
    try:
        raise RuntimeError("error " + SECRET)
    except RuntimeError:
        logging.getLogger("fixture").exception("message %s", SECRET)
    captured = capsys.readouterr().err
    assert SECRET not in captured and "error ***" in captured and "message ***" in captured


def test_logging_failclosed_on_oversize_filter(monkeypatch):
    monkeypatch.setenv("API_SECRET", "x"*65537)
    record = logging.LogRecord("fixture", logging.ERROR, "", 1, "error %s", ("private",), None)
    assert SecretLogFilter().filter(record)
    assert record.args == () and "supprimé" in str(record.msg)


def test_test_output_redacted_before_truncation(tmp_path, monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", SECRET)
    monkeypatch.delenv("AGENT_RUNNER_URL", raising=False)
    monkeypatch.setattr(tests_runner, "_local_run", lambda *a, **k: git_ops.CmdResult(1, SECRET, "bad " + SECRET))
    result = tests_runner.run(["npm"], tmp_path)
    assert result.stdout == "***" and result.stderr == "bad ***"


def test_git_raw_semantics_not_changed_log_excerpt_redacted(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("GITLAB_TOKEN", SECRET)
    monkeypatch.setattr(git_ops, "run_in_process_group",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, SECRET, SECRET))
    with caplog.at_level(logging.WARNING):
        result = git_ops.run(["git", "diff"], tmp_path)
    assert result.stdout == SECRET
    assert SECRET not in caplog.text


def test_telegram_masks_env_and_constructor_token(monkeypatch):
    own = "telegram-own-token-987654321"
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    client = TelegramClient(own)
    post = Mock(return_value=Mock(status_code=200, ok=True))
    monkeypatch.setattr(client, "_post", post)
    assert client.send_message("chat", f"{SECRET} {own}")
    assert post.call_args.args[2] == "*** ***"


def test_gitlab_masks_note_and_mr_with_constructor_token(monkeypatch):
    own = "gitlab-own-token-987654321"
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    client = GitLabClient(own)
    response = Mock(status_code=201)
    response.json.return_value = {"web_url": "https://gitlab.com/test/-/merge_requests/1"}
    post = Mock(return_value=response)
    monkeypatch.setattr(client, "_post", post)
    # Lot 42 : la pré-vérification de MR passe par un GET — sans réponse (aucune MR).
    monkeypatch.setattr(client, "_get", Mock(return_value=Mock(status_code=200, json=Mock(return_value=[]))))
    client.post_note("project", 1, f"{SECRET} {own}")
    assert post.call_args.kwargs["json"]["body"] == "*** ***"
    client.create_merge_request("project", "feature", "main", SECRET, own, False)
    assert post.call_args.kwargs["json"]["title"] == "***"
    assert post.call_args.kwargs["json"]["description"] == "***"


def test_logging_filter_on_user_added_handler():
    # Custom external handlers must install filter explicitly; API is exposed.
    handler = logging.StreamHandler(io.StringIO())
    handler.addFilter(SecretLogFilter())
    assert len(handler.filters) == 1


def test_unknown_encoded_secret_intentionally_not_claimed():
    import base64
    encoded = base64.b64encode(SECRET.encode()).decode()
    assert redact_known(encoded, {"API_KEY": SECRET}) == encoded


def test_raw_quota_preserved_across_append_retries(tmp_path, monkeypatch):
    monkeypatch.setenv("CUSTOM_SECRET", SECRET)
    path = tmp_path / "retry.log"
    with bounded_log.BoundedLog(path, 1024, append=False) as first:
        first.write(SECRET * 20)
    assert not first.overflow and path.stat().st_size < first.raw_size
    with bounded_log.BoundedLog(path, 1024, append=True, raw_start=first.raw_size) as second:
        second.write(SECRET * 20)
    assert second.overflow and SECRET.encode() not in path.read_bytes()



def test_explicit_test_env_secret_filtered_without_parent_env(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("AGENT_RUNNER_URL", raising=False)
    monkeypatch.setattr(git_ops, "run_in_process_group",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, SECRET, SECRET))
    with caplog.at_level(logging.WARNING):
        result = tests_runner.run(["npm", "test"], tmp_path, env={"CUSTOM_API_KEY": SECRET})
    assert result.stdout == result.stderr == "***"
    assert SECRET not in caplog.text
