"""Bounded output for one desktop run, shared by the backend and Qt launcher."""

from contextlib import suppress
from pathlib import Path
import subprocess
from threading import Lock, Thread


MAX_LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 4


class RotatingLog:
    """Write redacted UTF-8 lines or raw client bytes without adding delimiters."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = Lock()
        # Reopening the window within one run should retain the earlier diagnostics.
        self._file = path.open("ab")

    def _rotate(self):
        self._file.close()  # Windows requires closing our own handle before renaming.
        for number in range(LOG_BACKUPS, 0, -1):
            source = self.path if number == 1 else self.path.with_name(f"{self.path.name}.{number - 1}")
            if source.exists():
                source.replace(self.path.with_name(f"{self.path.name}.{number}"))
        self._file = self.path.open("xb")

    def write(self, value: str | bytes):
        text = isinstance(value, str)
        remaining = memoryview(value.encode("utf-8") if text else value)
        # A locked backup or full disk must not stop the backend or the pipe reader.
        # Retry on the next write, never append beyond the limit if rotation failed.
        with self._lock, suppress(OSError):
            if self._file.closed:
                self._file = self.path.open("ab")
            while remaining:
                size = min(len(remaining), MAX_LOG_BYTES)
                if text and size < len(remaining):
                    while remaining[size] & 0xC0 == 0x80:
                        size -= 1
                if self._file.tell() + size > MAX_LOG_BYTES:
                    self._rotate()
                self._file.write(remaining[:size])
                remaining = remaining[size:]
        return len(value)

    def flush(self):
        with self._lock, suppress(OSError):
            if not self._file.closed:
                self._file.flush()

    def close(self):
        with self._lock, suppress(OSError):
            self._file.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _drain_client(stream, output):
    # Read available bytes even when Qt emits no newline. Only the supervisor
    # holds the file, so rotating never requires reopening a child process handle.
    with suppress(OSError), stream, output:
        while chunk := stream.read1(64 * 1024):
            output.write(chunk)
            output.flush()


def start_logged_client(command, log: Path, *, env, creationflags):
    output = RotatingLog(log)
    proc = None
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, env=env, creationflags=creationflags)
        proc._forgepilot_log_thread = Thread(target=_drain_client, args=(proc.stdout, output),
                                             name="client-log", daemon=True)
        proc._forgepilot_log_thread.start()
        return proc
    except BaseException:
        output.close()
        if proc is not None:
            proc.stdin.close()
            proc.stdout.close()
            proc.kill()
            proc.wait(timeout=5)
        raise


def finish_client_log(proc) -> bool:
    """Drain after closing the client job, without hanging on a leftover pipe handle."""
    thread = getattr(proc, "_forgepilot_log_thread", None)
    if thread is None:
        return True
    thread.join(timeout=2)
    return not thread.is_alive()
