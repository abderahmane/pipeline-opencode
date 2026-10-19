"""Tests de opencode_pipeline.lock."""
from __future__ import annotations

import datetime as dt
import os

from opencode_pipeline.lock import DEFAULT_STALE_MINUTES, acquire_lock, release_lock


def test_acquire_lock_when_absent(tmp_path):
    lock_file = tmp_path / ".pipeline-lock"
    ok, msg = acquire_lock(lock_file)
    assert ok is True
    assert lock_file.exists()


def test_acquire_lock_fails_when_already_locked(tmp_path):
    lock_file = tmp_path / ".pipeline-lock"
    acquire_lock(lock_file)
    ok, msg = acquire_lock(lock_file)
    assert ok is False
    assert "déjà en cours" in msg


def test_acquire_lock_succeeds_when_stale(tmp_path):
    lock_file = tmp_path / ".pipeline-lock"
    lock_file.write_text("ancien verrou")
    # Rend le verrou plus vieux que le seuil par défaut pour simuler un run planté
    stale_time = (dt.datetime.now() - dt.timedelta(minutes=DEFAULT_STALE_MINUTES + 5)).timestamp()
    os.utime(lock_file, (stale_time, stale_time))

    ok, msg = acquire_lock(lock_file)
    assert ok is True


def test_release_lock_removes_file(tmp_path):
    lock_file = tmp_path / ".pipeline-lock"
    acquire_lock(lock_file)
    assert lock_file.exists()
    release_lock(lock_file)
    assert not lock_file.exists()


def test_release_lock_missing_file_does_not_raise(tmp_path):
    lock_file = tmp_path / "jamais-cree.lock"
    release_lock(lock_file)  # ne doit pas lever d'exception


# ---------------------------------------------------------------------------
# stale_minutes configurable (plus une constante en dur)
# ---------------------------------------------------------------------------

def test_acquire_lock_respects_custom_stale_minutes_still_active(tmp_path):
    """Avec un seuil personnalisé plus court, un verrou 'jeune' selon le défaut
    doit être considéré périmé si on lui passe un seuil plus strict."""
    lock_file = tmp_path / ".pipeline-lock"
    lock_file.write_text("verrou")
    age = (dt.datetime.now() - dt.timedelta(minutes=10)).timestamp()
    os.utime(lock_file, (age, age))

    # Avec le défaut (120 min), encore actif
    ok, _ = acquire_lock(lock_file, stale_minutes=DEFAULT_STALE_MINUTES)
    assert ok is False

    # Avec un seuil personnalisé de 5 min, ce même verrou de 10 min est périmé
    ok2, _ = acquire_lock(lock_file, stale_minutes=5)
    assert ok2 is True


def test_acquire_lock_respects_custom_stale_minutes_still_blocking(tmp_path):
    """Un seuil personnalisé plus long doit bloquer un verrou que le défaut
    aurait laissé passer comme périmé."""
    lock_file = tmp_path / ".pipeline-lock"
    lock_file.write_text("verrou")
    age = (dt.datetime.now() - dt.timedelta(minutes=150)).timestamp()  # > défaut (120)
    os.utime(lock_file, (age, age))

    # Avec le défaut, périmé -> acquisition réussie
    ok, _ = acquire_lock(lock_file, stale_minutes=DEFAULT_STALE_MINUTES)
    assert ok is True

    # Avec un seuil personnalisé de 300 min, ce verrou de 150 min est toujours actif
    lock_file.write_text("verrou")
    os.utime(lock_file, (age, age))
    ok2, msg2 = acquire_lock(lock_file, stale_minutes=300)
    assert ok2 is False
    assert "déjà en cours" in msg2


# ---------------------------------------------------------------------------
# Lot 6 : création atomique, remplacement d'un verrou périmé sans course
# ---------------------------------------------------------------------------

def test_stale_lock_is_replaced_without_leftover_file(tmp_path):
    lock_file = tmp_path / ".pipeline-lock"
    lock_file.write_text("ancien")
    old = (dt.datetime.now() - dt.timedelta(minutes=DEFAULT_STALE_MINUTES + 5)).timestamp()
    os.utime(lock_file, (old, old))
    assert acquire_lock(lock_file)[0] is True
    assert lock_file.read_text() != "ancien"
    assert [p.name for p in tmp_path.iterdir()] == [".pipeline-lock"]
    assert acquire_lock(lock_file)[0] is False


def test_lock_left_by_a_crashed_run_is_taken_over_whatever_its_age(tmp_path):
    """Remplace l'ancien test du renommage : avec flock, un verrou au nouveau format
    non tenu par un processus vivant (run planté) est repris immédiatement."""
    from opencode_pipeline import lock as lock_mod

    lock_file = tmp_path / ".pipeline-lock"
    lock_file.write_text(lock_mod._MARKER + " 2026-01-01T00:00:00Z pid=1")
    ok, _ = acquire_lock(lock_file, stale_minutes=10_000)
    assert ok is True
    release_lock(lock_file)
    assert [p.name for p in tmp_path.iterdir()] == []
