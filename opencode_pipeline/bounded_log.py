"""Capture stdout bornée : un pipe drainé, pas de communicate() en RAM ni spool illimité."""
from __future__ import annotations

import logging
import os
import selectors
import stat
import threading
from collections.abc import Mapping
from pathlib import Path

from .output_redaction import SecretStream

logger = logging.getLogger(__name__)
LIMIT_MARKER = b"\n[OUTPUT_LIMIT] sortie au-dela du plafond ; execution refusee\n"
TAIL_MARKER = "[sortie retournée tronquée : fin du log ; fichier complet dans le viewer]\n"


def output_limits() -> tuple[int, int]:
    def value(name: str, default: int, low: int, high: int) -> int:
        try:
            number = int(os.environ.get(name, str(default)))
        except ValueError:
            raise ValueError(f"{name} invalide") from None
        if not low <= number <= high:
            raise ValueError(f"{name} hors limites ({low}..{high})")
        return number
    maximum = value("OPENCODE_LOG_MAX_BYTES", 32 * 1024 * 1024, 1024, 64 * 1024 * 1024)
    returned = value("OPENCODE_RETURN_MAX_BYTES", 1024 * 1024, 256, 4 * 1024 * 1024)
    if returned > maximum:
        raise ValueError("OPENCODE_RETURN_MAX_BYTES doit être <= OPENCODE_LOG_MAX_BYTES")
    return maximum, returned


def read_tail(path: Path, maximum: int, *, marker: bool = True) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("log non régulier ou lien multiple")
        offset = max(0, info.st_size - maximum)
        source.seek(offset)
        # Lecture bornée même si un autre processus ajoute des données.
        data = source.read(maximum)
        if offset:
            # Évite une séquence UTF-8 partielle à la frontière de la fenêtre.
            while data and 0x80 <= data[0] <= 0xBF:
                data = data[1:]
        result = data.decode("utf-8", "replace")
        return (TAIL_MARKER if marker and offset else "") + result


class BoundedLog:
    """Un fileno pour subprocess, write(str) pour client distant et doubles de test.
    Une fois plein, draine et jette la suite jusqu'à l'arrêt de la commande.
    Le plafond inclut tous les retries du même fichier ; l'appelant refuse le succès.
    """
    def __init__(self, path: Path, maximum: int, *, append: bool,
                 secret_env: Mapping[str, str] | None = None, raw_start: int = 0) -> None:
        self.redactor = SecretStream(os.environ, secret_env or {})
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        self.fd = os.open(path, flags, 0o600)
        info = os.fstat(self.fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(self.fd)
            raise OSError("log non régulier ou lien multiple")
        if info.st_size > maximum:
            os.close(self.fd)
            raise OSError("log existant au-delà du plafond")
        if not append:
            os.ftruncate(self.fd, 0)
        self.size = info.st_size if append else 0
        os.lseek(self.fd, self.size, os.SEEK_SET)
        self.maximum = maximum
        self.raw_size = max(self.size, raw_start)
        self.overflow = False
        self.error: OSError | None = None
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        self.thread = threading.Thread(target=self._drain, daemon=True)
        try:
            self.thread.start()
        except BaseException:
            os.close(self.read_fd)
            os.close(self.write_fd)
            os.close(self.fd)
            raise

    def fileno(self) -> int:
        return self.write_fd

    def _write_bytes(self, data: bytes) -> None:
        with self.lock:
            self.raw_size += len(data)
            self._store_bytes(self.redactor.feed(data))
            # Ne pas transformer une sortie gigantesque en succès par masquage.
            if self.raw_size > self.maximum - len(LIMIT_MARKER) and not self.overflow:
                self._store_bytes(b"", force_overflow=True)

    def _store_bytes(self, data: bytes, *, force_overflow: bool = False) -> None:
        with self.lock:
            available = max(0, self.maximum - len(LIMIT_MARKER) - self.size)
            stored = data[:available]
            while stored:
                n = os.write(self.fd, stored)
                if n <= 0:
                    raise OSError("écriture log interrompue")
                self.size += n
                stored = stored[n:]
            if (len(data) > available or force_overflow) and not self.overflow:
                self.overflow = True
                room = max(0, self.maximum - self.size)
                notice = LIMIT_MARKER[:room]
                while notice:
                    n = os.write(self.fd, notice)
                    if n <= 0:
                        raise OSError("écriture du marqueur interrompue")
                    self.size += n
                    notice = notice[n:]

    def write(self, text: str) -> int:
        # Client distant : texte déjà borné par agent_server ; éviter encodage géant.
        for offset in range(0, len(text), 16384):
            self._write_bytes(text[offset:offset + 16384].encode("utf-8"))
        return len(text)

    def flush(self) -> None:
        pass  # os.write, pas de buffer Python

    def _drain(self) -> None:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.read_fd, selectors.EVENT_READ)
                remaining = 1024 * 1024
                while True:
                    if not selector.select(0.05):
                        if self.stopped.is_set():
                            break
                        continue
                    try:
                        data = os.read(self.read_fd, 65536)
                    except BlockingIOError:
                        if self.stopped.is_set():
                            break
                        continue
                    if not data:
                        break
                    self._write_bytes(data)
                    if self.stopped.is_set():
                        remaining -= len(data)
                        if remaining <= 0:
                            break
        except OSError as exc:
            self.error = exc
        finally:
            try:
                with self.lock:
                    self._store_bytes(self.redactor.finish())
            except OSError as exc:
                self.error = exc
            finally:
                os.close(self.read_fd)

    def __enter__(self) -> BoundedLog:
        return self

    def __exit__(self, *_args: object) -> None:
        os.close(self.write_fd)
        self.stopped.set()
        self.thread.join()
        os.close(self.fd)
