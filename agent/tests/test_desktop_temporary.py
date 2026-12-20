"""Desktop launcher cleanup must stay within its own files even for custom --config paths."""
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from forgepilot import desktop_temporary as temporary


_NOW = 1_900_000_000
_CUTOFF = _NOW - 24 * 60 * 60


def aged_file(path, modified=_CUTOFF - 1):
    path.write_bytes(b"data")
    os.utime(path, (modified, modified))
    return path


def test_only_stale_files_in_the_launcher_directory_are_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(temporary, "time", SimpleNamespace(time=lambda: _NOW))
    root = tmp_path / "ForgePilot/launcher/ABCDEF0123456789"
    root.mkdir(parents=True)
    uid = uuid4().hex
    stale = ["runtime.tmp", "restart-request.tmp", f"start-{uid}.json", f"start-{uid}.tmp",
             f"config.json.{uid}.tmp", f".forgepilot-desktop-{uid}.tmp"]
    keep = ["config.json", "runtime.json", "restart-request.json", "configuration.lock",
            f"api-key-{uid}.dpapi", f"models-v2-{uid}.json", "history.sqlite3", "notes.tmp",
            "start-user.json", f"start-{uid}.json.bak", f"other.json.{uid}.tmp"]
    for name in stale + keep:
        aged_file(root / name)
    boundary = aged_file(root / f"start-{uuid4().hex}.json", _CUTOFF)
    fresh = aged_file(root / f".forgepilot-desktop-{uuid4().hex}.tmp", _NOW)
    subdirectory = root / f"start-{uuid4().hex}.tmp"
    subdirectory.mkdir()
    nested = aged_file(subdirectory / "runtime.tmp")

    temporary.cleanup_stale_temporary(root / "config.json")

    assert all(not (root / name).exists() for name in stale)
    assert all((root / name).read_bytes() == b"data" for name in keep)
    assert boundary.exists() and fresh.exists() and nested.exists()


def test_shared_directory_protects_custom_config_generic_names_and_hardlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(temporary, "time", SimpleNamespace(time=lambda: _NOW))
    config = aged_file(tmp_path / f"start-{uuid4().hex}.json")
    protected = [config, aged_file(tmp_path / "runtime.tmp"), aged_file(tmp_path / "restart-request.tmp")]
    alias = tmp_path / f"start-{uuid4().hex}.tmp"
    alias.hardlink_to(protected[-1])
    staging = aged_file(tmp_path / f"{config.name}.{uuid4().hex}.tmp")
    handshake = aged_file(tmp_path / f"start-{uuid4().hex}.json")

    temporary.cleanup_stale_temporary(config)

    assert all(path.exists() for path in [*protected, alias])
    assert not staging.exists() and not handshake.exists()


def test_cleanup_skips_directory_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(temporary, "time", SimpleNamespace(time=lambda: _NOW))
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = aged_file(outside / f"start-{uuid4().hex}.json")
    alias = tmp_path / "launcher"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(outside)],
                       check=True, capture_output=True)
    else:
        alias.symlink_to(outside, target_is_directory=True)

    temporary.cleanup_stale_temporary(alias / "config.json")
    assert victim.exists()


def test_cleanup_is_best_effort_on_busy_or_missing_files(tmp_path, monkeypatch):
    monkeypatch.setattr(temporary, "time", SimpleNamespace(time=lambda: _NOW))
    busy = aged_file(tmp_path / f"start-{uuid4().hex}.json")
    other = aged_file(tmp_path / f"start-{uuid4().hex}.json")
    original = Path.unlink

    def unlink(path):
        if path == busy:
            raise PermissionError
        original(path)

    monkeypatch.setattr(Path, "unlink", unlink)
    temporary.cleanup_stale_temporary(tmp_path / "missing/config.json")
    temporary.cleanup_stale_temporary(tmp_path / "config.json")
    assert busy.exists() and not other.exists()


def test_json_writer_retries_sharing_violation_without_reusing_sibling_file(tmp_path, monkeypatch):
    target = tmp_path / "runtime.json"
    sibling = aged_file(tmp_path / "runtime.tmp")
    original = Path.replace
    attempts = []

    def replace(path, destination):
        attempts.append(path)
        if len(attempts) == 1:
            raise PermissionError
        return original(path, destination)

    monkeypatch.setattr(Path, "replace", replace)
    temporary.write_json(target, {"status": "就绪"})
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert temporary.DESKTOP_TEMPORARY_NAME.fullmatch(attempts[0].name)
    assert not attempts[0].exists() and sibling.read_bytes() == b"data"
    assert json.loads(target.read_text(encoding="utf-8")) == {"status": "就绪"}


def test_json_write_and_replace_failures_preserve_last_state_and_discard_staging(tmp_path, monkeypatch):
    target = aged_file(tmp_path / "runtime.json")
    with pytest.raises(UnicodeEncodeError):
        temporary.write_json(target, {"invalid": "\ud800"})
    assert list(tmp_path.iterdir()) == [target]

    def busy(*_):
        raise PermissionError("reader still open")

    ticks = iter([0.0, 2.0])
    monkeypatch.setattr(temporary, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(Path, "replace", busy)
    with pytest.raises(PermissionError, match="reader still open"):
        temporary.write_json(target, {"status": "failed"})
    assert list(tmp_path.iterdir()) == [target]
    assert target.read_bytes() == b"data"
