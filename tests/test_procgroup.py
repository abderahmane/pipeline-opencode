"""Tests de procgroup.run_in_process_group : au timeout, TOUT l'arbre de processus est tué.

Deux familles :
- avec de VRAIS processus (POSIX). Un script lance un petit-enfant qui IGNORE SIGTERM et
  hérite du pipe de sortie : c'est le pire cas réel (karma → ChromeHeadless, serveur
  opencode). Couvre aussi run_task et git_ops.run de bout en bout ;
- avec un Popen factice : la séquence exacte des signaux, indépendamment de l'OS."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from opencode_pipeline.git_ops import _to_text, run
from opencode_pipeline.opencode_runner import run_task
from opencode_pipeline.procgroup import run_in_process_group

posix_only = pytest.mark.skipif(os.name != "posix", reason="groupes de processus POSIX")

# Le chef :
# - lance un petit-enfant qui ignore SIGTERM (seul SIGKILL l'arrête) et qui hérite de stdout ;
# - écrit le pid de ce petit-enfant ;
# - signale qu'il a démarré, puis dort.
_TREE = textwrap.dedent("""\
    import os, subprocess, sys, time
    child = subprocess.Popen([sys.executable, "-c",
        "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)"])
    pidfile = os.environ.get("PIDFILE") or sys.argv[1]
    with open(pidfile + ".tmp", "w") as f:
        f.write(str(child.pid))
    os.replace(pidfile + ".tmp", pidfile)
    print("debut", flush=True)
    time.sleep(120)
""")


def _tree(tmp_path):
    script = tmp_path / "tree.py"
    script.write_text(_TREE)
    return script, tmp_path / "grandchild.pid"


def _grandchild(pidfile) -> int:
    return int(pidfile.read_text())


def _alive(pid: int) -> bool:
    """Vivant = existe et n'est pas un zombie. Un zombie est déjà mort : il attend seulement
    d'être récupéré, ce qui est fréquent dans un conteneur sans init."""
    if Path("/proc").is_dir():
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return False
        return state not in ("Z", "X")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _eventually_dead(pid: int, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _cleanup(pidfile) -> None:
    try:
        os.kill(int(pidfile.read_text()), signal.SIGKILL)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# Vrais processus
# ---------------------------------------------------------------------------

@posix_only
def test_completed_command_behaves_like_subprocess_run():
    proc = run_in_process_group(
        [sys.executable, "-c", "import sys; print('ok'); sys.exit(3)"], capture_output=True, text=True, timeout=30,
    )
    assert (proc.returncode, proc.stdout) == (3, "ok\n")


@posix_only
def test_missing_binary_raises_file_not_found_like_subprocess_run():
    with pytest.raises(FileNotFoundError):
        run_in_process_group(["commande-qui-n-existe-pas-42"], timeout=5)


@posix_only
def test_plain_subprocess_run_leaves_the_grandchild_alive(tmp_path):
    """Le bug corrigé, démontré : subprocess.run ne tue que le processus direct."""
    script, pidfile = _tree(tmp_path)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            subprocess.run([sys.executable, str(script), str(pidfile)], capture_output=True, timeout=3)
        assert _alive(_grandchild(pidfile))
    finally:
        _cleanup(pidfile)


@posix_only
def test_timeout_kills_the_whole_tree_and_keeps_the_partial_output(tmp_path):
    script, pidfile = _tree(tmp_path)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired) as excinfo:
            run_in_process_group(
                [sys.executable, str(script), str(pidfile)],
                capture_output=True, text=True, timeout=3, kill_grace_sec=1,
            )
        elapsed = time.monotonic() - started
        assert _eventually_dead(_grandchild(pidfile))
        assert "debut" in _to_text(excinfo.value.stdout)
        assert elapsed < 3 + 1 + 5  # pas de blocage sur le pipe que le petit-enfant gardait ouvert
    finally:
        _cleanup(pidfile)


@posix_only
def test_timeout_with_output_redirected_to_a_file(tmp_path):
    """Cas de run_task : la sortie va directement dans le fichier de log."""
    script, pidfile = _tree(tmp_path)
    log = tmp_path / "task.log"
    try:
        with open(log, "w") as f, pytest.raises(subprocess.TimeoutExpired):
            run_in_process_group(
                [sys.executable, str(script), str(pidfile)],
                stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=3, kill_grace_sec=1,
            )
        assert _eventually_dead(_grandchild(pidfile))
        assert "debut" in log.read_text()
    finally:
        _cleanup(pidfile)


@posix_only
def test_run_task_timeout_kills_everything_opencode_started(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text(f"#!{sys.executable}\n{_TREE}")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    pidfile = tmp_path / "grandchild.pid"
    try:
        code, output = run_task(
            tmp_path, "tâche", "model", timeout=3, log_file=tmp_path / "logs" / "task.log",
            extra_env={"PIDFILE": str(pidfile)},
        )
        assert code == 124 and "[TIMEOUT]" in output
        assert _eventually_dead(_grandchild(pidfile))
    finally:
        _cleanup(pidfile)


@posix_only
def test_git_ops_run_timeout_kills_the_test_runner_tree(tmp_path):
    """npm test → karma → ChromeHeadless : le navigateur ne doit pas survivre au timeout."""
    script, pidfile = _tree(tmp_path)
    try:
        result = run([sys.executable, str(script), str(pidfile)], cwd=tmp_path, timeout=3)
        assert result.exit_code == 124 and "[timeout dépassé]" in result.stderr
        assert "debut" in result.stdout
        assert _eventually_dead(_grandchild(pidfile))
    finally:
        _cleanup(pidfile)


# ---------------------------------------------------------------------------
# Popen factice : séquence des signaux
# ---------------------------------------------------------------------------

class _FakeGroup:
    """Remplace subprocess.Popen et os.killpg, et note les signaux envoyés au groupe."""

    def __init__(self, monkeypatch, communicate_effects, killpg_error=None):
        self.signals = []
        self.popen_kwargs = None
        group = self

        class FakePopen:
            def __init__(self, cmd, **kwargs):
                group.popen_kwargs = kwargs
                self.args, self.pid, self.returncode = cmd, 4242, None
                self.stdin = self.stdout = self.stderr = None
                self._effects = list(communicate_effects)

            def communicate(self, input=None, timeout=None):
                effect = self._effects.pop(0)
                if isinstance(effect, BaseException):
                    raise effect
                if self.returncode is None:
                    self.returncode = 0
                return effect

            def wait(self, timeout=None):
                if self.returncode is None:
                    self.returncode = -signal.SIGTERM
                return self.returncode

            def send_signal(self, sig):
                group.signals.append(("direct", sig))

        def fake_killpg(pgid, sig):
            group.signals.append((pgid, sig))
            if killpg_error is not None:
                raise killpg_error

        monkeypatch.setattr(subprocess, "Popen", FakePopen)
        monkeypatch.setattr(os, "killpg", fake_killpg)


@posix_only
def test_timeout_sends_sigterm_then_sigkill_to_the_group_and_reraises_with_output(monkeypatch):
    group = _FakeGroup(monkeypatch, [subprocess.TimeoutExpired(["opencode"], 1, output=b"par"), ("partiel", "")])
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(["opencode", "run"], capture_output=True, text=True, timeout=1, kill_grace_sec=0)

    assert group.signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]
    assert excinfo.value.stdout == "partiel" and excinfo.value.timeout == 1
    assert group.popen_kwargs["start_new_session"] is True


@posix_only
def test_success_returns_completed_process_and_signals_nothing(monkeypatch):
    group = _FakeGroup(monkeypatch, [("ok", "")])
    proc = run_in_process_group(["git", "status"], capture_output=True, text=True, timeout=5)

    assert (proc.returncode, proc.stdout, proc.args) == (0, "ok", ["git", "status"])
    assert group.signals == []
    assert group.popen_kwargs["stdout"] == subprocess.PIPE == group.popen_kwargs["stderr"]


@posix_only
def test_interrupt_kills_the_group_and_propagates(monkeypatch):
    """Le groupe séparé ne reçoit plus le Ctrl-C / SIGTERM du pipeline : on le tue nous-mêmes."""
    group = _FakeGroup(monkeypatch, [KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        run_in_process_group(["opencode", "run"], timeout=60)
    assert group.signals == [(4242, signal.SIGKILL)]


@posix_only
def test_a_group_already_gone_is_not_an_error(monkeypatch):
    _FakeGroup(monkeypatch, [subprocess.TimeoutExpired(["npm"], 1), ("", "")], killpg_error=ProcessLookupError())
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_process_group(["npm", "test"], capture_output=True, text=True, timeout=1, kill_grace_sec=0)


def test_capture_output_with_explicit_stdout_is_rejected_like_subprocess_run():
    with pytest.raises(ValueError):
        run_in_process_group(["true"], capture_output=True, stdout=subprocess.DEVNULL)
