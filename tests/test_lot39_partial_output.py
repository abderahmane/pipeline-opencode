"""Tests du lot 39 : conservation des sorties partielles au timeout (procgroup).

Trois défauts reproduits avant correction :
- UnicodeDecodeError (décode strict d'une séquence multi-octets coupée par le
  SIGKILL, ou d'octets invalides) hérite de ValueError : le ``except ValueError``
  de _drain l'avalait et renvoyait (None, None) — TOUTE la sortie partielle était
  perdue (stdout=None) ;
- le même décode strict levait hors contrat sur le chemin nominal (sans timeout) :
  UnicodeDecodeError n'est ni TimeoutExpired ni OSError ;
- la sortie partielle restait en bytes en mode texte quand un descendant sorti du
  groupe gardait le tube ouvert.

Les processus sont factices, courts et déterministes : aucun service externe."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from opencode_pipeline.procgroup import _drain, _recovered_output, run_in_process_group

posix_only = pytest.mark.skipif(os.name != "posix", reason="groupes de processus POSIX")

# Le 1er octet de 'é' seul : séquence UTF-8 coupée nette par le SIGKILL.
UTF8_SPLIT = "import os,time; os.write(1, 'é'.encode()[:1]); time.sleep(30)"
UTF8_INVALID = "import os,time; os.write(1, b'avant\\xffapres'); time.sleep(30)"


# ---------------------------------------------------------------------------
# Perte confirmée : séquence coupée / octets invalides au timeout
# ---------------------------------------------------------------------------

@posix_only
def test_utf8_split_by_the_kill_keeps_the_partial_output_in_text_mode():
    """AVANT le lot : stdout=None (perte totale). APRÈS : str lisible, pas d'exception."""
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(
            [sys.executable, "-c", UTF8_SPLIT],
            capture_output=True, text=True, timeout=0.2, kill_grace_sec=0.1,
        )
    out = excinfo.value.stdout
    assert isinstance(out, str) and "\ufffd" in out


@posix_only
def test_invalid_utf8_keeps_the_partial_output_in_text_mode():
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(
            [sys.executable, "-c", UTF8_INVALID],
            capture_output=True, text=True, timeout=0.2, kill_grace_sec=0.1,
        )
    assert excinfo.value.stdout == "avant\ufffdapres"


@posix_only
def test_utf8_split_in_binary_mode_keeps_the_raw_bytes():
    """Mode binaire : les octets bruts sont restitués tels quels, sans décodage."""
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(
            [sys.executable, "-c", UTF8_SPLIT],
            capture_output=True, timeout=0.2, kill_grace_sec=0.1,
        )
    assert b"\xc3" in (excinfo.value.stdout or b"")


@posix_only
def test_invalid_utf8_on_clean_exit_returns_text_instead_of_crashing():
    """Chemin nominal (pas de timeout) : subprocess lèverait UnicodeDecodeError, hors
    contrat. Le pipeline reçoit un CompletedProcess normal avec du texte lisible."""
    proc = run_in_process_group(
        [sys.executable, "-c", "import os; os.write(1, b'avant\\xffapres')"],
        capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0 and proc.stdout == "avant\ufffdapres"


# ---------------------------------------------------------------------------
# Mode texte vs binaire avec descendant gardant le tube ouvert
# ---------------------------------------------------------------------------

@posix_only
def test_escaped_descendant_holding_the_pipe_still_returns_text_and_is_killed():
    """Un descendant setsid garde stdout ouvert : le drain expire, la sortie partielle
    doit revenir en str (AVANT : bytes), le descendant doit être tué, sans blocage."""
    script = textwrap.dedent("""\
        import subprocess, sys
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         start_new_session=True)
        print("partial", flush=True)
    """)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=0.2, kill_grace_sec=0.1,
        )
    out = excinfo.value.stdout
    assert isinstance(out, str) and out.count("partial") == 1
    assert time.monotonic() - started < 0.2 + 0.1 + 5


# ---------------------------------------------------------------------------
# Doublons, volume, sortie perdue par l'exception de wait()
# ---------------------------------------------------------------------------

def test_no_duplication_when_the_timeout_already_carried_partial_output(monkeypatch):
    """Le TimeoutExpired du 1er communicate porte déjà la sortie partielle : le drain
    restitue l'ensemble, sans jamais concaténer les deux."""
    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.args, self.pid, self.returncode = cmd, 4242, None
            self.stdin = self.stdout = self.stderr = None
            self.text_mode = True
            self._calls = 0

        def communicate(self, input=None, timeout=None):
            self._calls += 1
            if self._calls == 1:
                self.returncode = -9
                raise subprocess.TimeoutExpired(self.args, timeout, output=b"partiel")
            return "partiel", ""

        def wait(self, timeout=None):
            self.returncode = self.returncode or -9
            return self.returncode

        def send_signal(self, sig):
            pass

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(["opencode", "run"], capture_output=True, text=True, timeout=1, kill_grace_sec=0)
    assert excinfo.value.stdout == "partiel"
    assert excinfo.value.stdout.count("partiel") == 1


@posix_only
def test_output_larger_than_the_pipe_buffer_is_kept_entirely():
    """La sortie produite AVANT le timeout revient en entier, même au-delà du tampon
    du tube (64 Ko) : aucune troncature au volume du pipe, aucun doublon."""
    payload = 200_000
    code = f"import sys,time; sys.stdout.write('x' * {payload}); sys.stdout.flush(); time.sleep(30)"
    with pytest.raises(subprocess.TimeoutExpired) as excinfo:
        run_in_process_group(
            [sys.executable, "-c", code],
            capture_output=True, text=True, timeout=0.3, kill_grace_sec=0.1,
        )
    out = excinfo.value.stdout or ""
    assert out.count("x") == payload


@posix_only
def test_recovered_output_joins_the_real_internal_buffers():
    """Les données lues par communicate() avant le timeout sont récupérables depuis
    les tampons internes de Popen, même après la mort du processus."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; print('partial', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            proc.communicate(timeout=0.2)
        proc.kill()
        proc.wait(timeout=5)
        out, err = _recovered_output(proc)
        assert out is not None and b"partial" in out
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def test_drain_recovers_when_the_exception_lost_the_output():
    """Course wait()/EOF : communicate() a tout lu puis lève TimeoutExpired sans
    sortie. _drain restitue les données depuis les tampons internes (tubes fermés :
    le communicate() de secours ne peut pas bloquer)."""
    out_stream, err_stream = type("S", (), {"closed": True, "encoding": "utf-8"})(), \
        type("S", (), {"closed": True, "encoding": "utf-8"})()

    class FakeProc:
        args = ["opencode", "run"]
        pid = 4242
        returncode = -9
        stdin = None
        stdout = out_stream
        stderr = err_stream
        text_mode = True
        _fileobj2output = {out_stream: [b"partial\n"], err_stream: []}

        def communicate(self, input=None, timeout=None):
            raise subprocess.TimeoutExpired(self.args, timeout)  # sortie perdue, comme wait()

    stdout, stderr = _drain(FakeProc(), 0.05, text_mode=True)  # type: ignore[arg-type]
    assert stdout == "partial\n" and stderr is None


def test_drain_decodes_when_the_strict_decode_fails():
    """UnicodeDecodeError pendant le drain (décode strict de CPython) : les données
    restituées sont décodées avec errors='replace' au lieu d'être perdues."""
    out_stream, err_stream = type("S", (), {"closed": True, "encoding": "utf-8"})(), \
        type("S", (), {"closed": True, "encoding": "utf-8"})()

    class FakeProc:
        args = ["opencode", "run"]
        pid = 4242
        returncode = -9
        stdin = None
        stdout = out_stream
        stderr = err_stream
        text_mode = True
        _fileobj2output = {out_stream: [b"avant\xffapres"], err_stream: []}

        def communicate(self, input=None, timeout=None):
            raise UnicodeDecodeError("utf-8", b"avant\xffapres", 5, 6, "invalid start byte")

    stdout, stderr = _drain(FakeProc(), 0.05, text_mode=True)  # type: ignore[arg-type]
    assert stdout == "avant\ufffdapres" and stderr is None


# ---------------------------------------------------------------------------
# Interruption pendant la collecte, commande suivante, fuites
# ---------------------------------------------------------------------------

def test_interruption_during_the_drain_kills_the_group_and_propagates(monkeypatch):
    """Un KeyboardInterrupt pendant le drain : SIGTERM+SIGKILL déjà envoyés au groupe,
    l'interruption se propage, aucun blocage."""
    signals = []

    class FakePopen:
        def __init__(self, cmd, **kwargs):
            self.args, self.pid, self.returncode = cmd, 4242, None
            self.stdin = self.stdout = self.stderr = None
            self.text_mode = False

        def communicate(self, input=None, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired(self.args, timeout)
            raise KeyboardInterrupt()

        def wait(self, timeout=None):
            self.returncode = -signal.SIGTERM
            return self.returncode

        def send_signal(self, sig):
            signals.append(("direct", sig))

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: signals.append((pgid, sig)))
    with pytest.raises(KeyboardInterrupt):
        run_in_process_group(["opencode", "run"], capture_output=True, timeout=1, kill_grace_sec=0)
    assert signals == [(4242, signal.SIGTERM), (4242, signal.SIGKILL)]


@posix_only
def test_next_command_runs_after_a_timeout_without_fd_leak():
    """Après un timeout, la commande suivante s'exécute normalement et aucun
    descripteur ne fuit."""
    before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(subprocess.TimeoutExpired):
        run_in_process_group(
            [sys.executable, "-c", "import time; print('p', flush=True); time.sleep(30)"],
            capture_output=True, text=True, timeout=0.2, kill_grace_sec=0.05,
        )
    ok = run_in_process_group(
        [sys.executable, "-c", "print('next')"], capture_output=True, text=True, timeout=10,
    )
    assert ok.returncode == 0 and ok.stdout.strip() == "next"
    assert len(os.listdir("/proc/self/fd")) <= before + 1
