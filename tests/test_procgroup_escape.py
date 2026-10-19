"""Tests du nettoyage des processus sortis du groupe (procgroup, lot 10)."""
from __future__ import annotations

from opencode_pipeline import procgroup
from opencode_pipeline.procgroup import (
    ProcInfo,
    find_escapees,
    kill_escapees,
    list_processes,
    parse_stat,
)


def test_parse_stat_handles_parentheses_in_the_name():
    assert parse_stat("123 (node (x)) S 45 123 120 0 0") == ProcInfo(123, 45, 123, 120, "S")
    assert parse_stat("n'importe quoi") is None


def test_list_processes_reads_a_proc_tree(tmp_path):
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "stat").write_text("7 (sh) R 1 7 7 0")
    (tmp_path / "self").mkdir()
    assert list_processes(tmp_path) == [ProcInfo(7, 1, 7, 7, "R")]


def test_find_escapees_keeps_only_new_direct_children():
    procs = [ProcInfo(20, 10, 10, 10, "S"), ProcInfo(50, 10, 50, 50, "S"), ProcInfo(51, 50, 50, 50, "S")]
    assert [p.pid for p in find_escapees(procs, 10, {20})] == [50]


def test_kill_escapees_kills_the_escaped_session_and_reaps_it(monkeypatch):
    rounds = iter([
        [ProcInfo(20, 10, 10, 10, "S"), ProcInfo(50, 10, 50, 50, "S"), ProcInfo(51, 50, 50, 50, "S"),
         ProcInfo(60, 1, 60, 60, "S"), ProcInfo(70, 1, 10, 10, "S")],
        [ProcInfo(50, 10, 50, 50, "Z")],
        [],
    ])
    killed, reaped = [], []
    monkeypatch.setattr(procgroup, "list_processes", lambda: next(rounds))
    monkeypatch.setattr(procgroup.os, "getpid", lambda: 10)
    monkeypatch.setattr(procgroup.os, "getsid", lambda pid: 10, raising=False)
    monkeypatch.setattr(procgroup.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(procgroup.os, "waitpid", lambda pid, flags: reaped.append(pid) or (pid, 0), raising=False)
    monkeypatch.setattr(procgroup.time, "sleep", lambda s: None)
    killed_list = kill_escapees({20})
    assert [p.pid for p in killed_list] == [50, 51]
    assert sorted(killed) == [50, 51] and 50 in reaped


def test_kill_escapees_captures_the_killed_process_identities(monkeypatch):
    """Le journal doit dire QUI a été tué (run réel #19 : « 1 processus tué » pendant un
    git fetch, indiagnosable sans l'identité). La cmdline est capturée AVANT le kill."""
    rounds = iter([
        [ProcInfo(50, 10, 50, 50, "S")],
        [],
    ])
    order = []
    monkeypatch.setattr(procgroup, "list_processes", lambda: next(rounds))
    monkeypatch.setattr(procgroup.os, "getpid", lambda: 10)
    monkeypatch.setattr(procgroup.os, "getsid", lambda pid: 10, raising=False)

    def fake_kill(pid, sig):
        order.append("kill")

    monkeypatch.setattr(procgroup.os, "kill", fake_kill)
    monkeypatch.setattr(procgroup.os, "waitpid", lambda pid, flags: (pid, 0), raising=False)
    monkeypatch.setattr(procgroup.time, "sleep", lambda s: None)

    def fake_cmdline(pid, limit=80):
        order.append("cmdline")
        return f"git-remote-https https://gitlab.com/x/y.git (pid {pid})"

    monkeypatch.setattr(procgroup, "_pid_cmdline", fake_cmdline)
    killed = kill_escapees({20})
    assert [p.pid for p in killed] == [50]
    assert killed[0].cmdline == "git-remote-https https://gitlab.com/x/y.git (pid 50)"
    assert order == ["cmdline", "kill"]  # cmdline lue avant le kill (/proc disparaît après)


def test_pid_cmdline_is_empty_when_proc_is_gone():
    assert procgroup._pid_cmdline(999999) == ""  # pid inexistant : lecture best-effort, pas d'exception
