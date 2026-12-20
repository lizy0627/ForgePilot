"""Desktop stdout/stderr retention, including a real subprocess writing to a pipe."""

from pathlib import Path
import sys

import pytest

from desktop import RedactedLog
from forgepilot import desktop_logs as logs


def test_backend_rotates_after_redaction_and_counts_utf8_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "MAX_LOG_BYTES", 16)
    path = tmp_path / "backend.log"
    with logs.RotatingLog(path) as output:
        writer = RedactedLog(output, "offline-sentinel")
        writer.write("诊断日志行\n")  # Exactly 16 bytes including the newline.
        assert path.stat().st_size == 16
        assert not (tmp_path / "backend.log.1").exists()
        writer.write("offline-")
        writer.write("sentinel")
        writer.finish()
    assert path.read_text(encoding="utf-8") == "[REDACTED]"
    assert (tmp_path / "backend.log.1").read_text(encoding="utf-8") == "诊断日志行\n"


def test_oversized_write_keeps_four_backups_and_complete_characters(tmp_path, monkeypatch):
    assert logs.MAX_LOG_BYTES == 5 * 1024 * 1024
    monkeypatch.setattr(logs, "MAX_LOG_BYTES", 5)
    path = tmp_path / "backend.log"
    with logs.RotatingLog(path) as output:
        output.write("一二三四五六")
    assert len(list(tmp_path.iterdir())) == 5
    backups = [tmp_path / f"backend.log.{i}" for i in range(4, 0, -1)]
    assert "".join(p.read_text(encoding="utf-8") for p in [*backups, path]) == "二三四五六"


def test_rotation_retries_after_a_locked_file_without_overshooting(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "MAX_LOG_BYTES", 8)
    path = tmp_path / "client.log"
    with logs.RotatingLog(path) as output:
        output.write(b"12345678")
        with monkeypatch.context() as patch:
            def locked(*args):
                raise PermissionError("log in use")

            patch.setattr(Path, "replace", locked)
            output.write(b"dropped")
            output.flush()
            assert path.read_bytes() == b"12345678"
        output.write(b"resumed")
    assert (tmp_path / "client.log.1").read_bytes() == b"12345678"
    assert path.read_bytes() == b"resumed"


def test_client_drains_both_streams_and_releases_handles_before_reopen(tmp_path, monkeypatch):
    monkeypatch.setattr(logs, "MAX_LOG_BYTES", 128 * 1024)
    path = tmp_path / "client.log"
    code = ("import sys; sys.stdout.buffer.write(b'\\x80' * 1048576); "
            "sys.stdout.flush(); sys.stderr.buffer.write(b'error-tail')")
    proc = logs.start_logged_client([sys.executable, "-I", "-c", code], path, env=None, creationflags=0)
    try:
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        assert logs.finish_client_log(proc)
    assert proc.stdout.closed
    assert len(list(tmp_path.iterdir())) == 5
    assert all(p.stat().st_size <= logs.MAX_LOG_BYTES for p in tmp_path.iterdir())
    assert (tmp_path / "client.log.4").read_bytes().startswith(b"\x80")
    assert path.read_bytes().endswith(b"error-tail")
    # A reader that still owns the file prevents rename on Windows.
    path.rename(tmp_path / "closed").rename(path)
    with logs.RotatingLog(path) as output:
        output.write(b"+reopened")
    assert path.read_bytes().endswith(b"error-tail+reopened")


def test_client_start_failure_releases_file(tmp_path):
    path = tmp_path / "client.log"
    with pytest.raises(OSError):
        logs.start_logged_client([str(tmp_path / "missing.exe")], path, env=None, creationflags=0)
    path.unlink()
