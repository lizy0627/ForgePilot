"""Exercise the real Windows sharing and deletion rules on isolated run directories."""

from datetime import datetime, timezone
import os
from types import SimpleNamespace

import pytest

from forgepilot import desktop_retention as retention


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows desktop retention")
NOW = 1_900_000_000
DAY = 24 * 60 * 60


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(retention, "time", SimpleNamespace(time=lambda: NOW))
    path = tmp_path / "logs/desktop"
    path.mkdir(parents=True)
    return path


def make_run(root, age=0):
    stamp = datetime.fromtimestamp(NOW - age, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run = root / f"{stamp}-aabbccdd"
    run.mkdir()
    (run / "launch-config.json").write_bytes(b"{}")
    return run


def test_newest_ten_runs_include_current_and_recent_failure_diagnostics(root):
    runs = [make_run(root, i) for i in range(13)]
    failure = runs[1] / "backend.log"
    failure.write_text("backend failed")
    (runs[2] / "backend.ready").touch()
    (runs[0] / "backend.ready").touch()
    for suffix in ("", ".1", ".2", ".3", ".4"):
        (runs[-1] / f"client.log{suffix}").touch()
    retention.prune_desktop_runs(runs[0])
    assert set(root.iterdir()) == set(runs[:10])
    assert failure.read_text() == "backend failed"
    assert not (runs[2] / "backend.ready").exists()
    assert (runs[0] / "backend.ready").exists()


def test_age_boundary_and_current_run_even_when_clock_changes(root):
    current = make_run(root, 9 * DAY)
    boundary = make_run(root, 7 * DAY)
    expired = make_run(root, 7 * DAY + 1)
    retention.prune_desktop_runs(current)
    assert current.exists() and boundary.exists()
    assert not expired.exists()


def test_crashed_snapshot_is_removed_after_a_day_without_removing_diagnostics(root):
    current, interrupted, saved, fresh = [make_run(root, age) for age in range(4)]
    for run in (interrupted, fresh):
        (run / "launch-config.json").unlink()
    for run, age in ((interrupted, DAY + 1), (saved, DAY + 1), (fresh, DAY)):
        temporary = run / "launch-config.tmp"
        temporary.touch()
        os.utime(temporary, (NOW - age, NOW - age))
    retention.prune_desktop_runs(current)
    assert not interrupted.exists()
    assert not (saved / "launch-config.tmp").exists()
    assert (saved / "launch-config.json").is_file()
    assert (fresh / "launch-config.tmp").is_file()


def test_byte_budget_counts_backups_and_current_but_never_removes_current(root, monkeypatch):
    assert retention.MAX_BYTES == 50 * 1024 * 1024
    monkeypatch.setattr(retention, "MAX_BYTES", 12)
    current, previous, oldest = [make_run(root, age) for age in range(3)]
    (current / "client.log").write_bytes(b"123")
    (previous / "backend.log.4").write_bytes(b"12345")
    retention.prune_desktop_runs(current)
    assert current.exists() and previous.exists() and not oldest.exists()
    (current / "client.log").write_bytes(b"z" * 13)
    retention.prune_desktop_runs(current)
    assert list(root.iterdir()) == [current]


@pytest.mark.parametrize("busy", ["launch-config.json", "backend.log", "client.log"])
def test_open_snapshot_or_legacy_log_protects_whole_run_until_closed(root, busy):
    current = make_run(root)
    live = make_run(root, 8 * DAY)
    expired = make_run(root, 9 * DAY)
    (live / "backend.log").write_bytes(b"running")
    (live / "client.log").touch()
    (live / "backend.ready").touch()
    before = set(live.iterdir())
    with (live / busy).open("rb"):
        retention.prune_desktop_runs(current)
        assert not expired.exists()
        assert set(live.iterdir()) == before
    retention.prune_desktop_runs(current)
    assert not live.exists()


def test_replaced_file_is_preserved_and_other_runs_still_cleaned(root, monkeypatch):
    current, replaced, expired = [make_run(root, age) for age in (0, 8 * DAY, 9 * DAY)]
    client = replaced / "client.log"
    client.touch()
    incoming = root / "incoming"
    incoming.write_bytes(b"unrelated")
    original = retention.file_access._open

    def swap(api, path, *args):
        if path == client:
            incoming.replace(path)
        return original(api, path, *args)

    monkeypatch.setattr(retention.file_access, "_open", swap)
    retention.prune_desktop_runs(current)
    assert client.read_bytes() == b"unrelated"
    assert (replaced / "launch-config.json").exists()
    assert not expired.exists()


def test_unknown_content_hardlinks_and_unrecognized_directories_are_untouched(root):
    current = make_run(root)
    protected = [make_run(root, 8 * DAY + i) for i in range(4)]
    (protected[0] / "notes.txt").write_text("mine")
    (protected[1] / "backend.log").mkdir()
    (protected[2] / "client.log").hardlink_to(protected[0] / "notes.txt")
    (protected[3] / "launch-config.json").unlink()
    (protected[3] / "backend.log").touch()
    for name in ("unrelated", "20261301T120000Z-00000000", "20261201T120000Z-abcd1234-extra"):
        run = root / name
        run.mkdir()
        (run / "launch-config.json").touch()
    expected = set(root.rglob("*"))
    retention.prune_desktop_runs(current)
    assert set(root.rglob("*")) == expected


def test_junction_at_run_or_log_root_is_never_followed(root, tmp_path):
    from _winapi import CreateJunction

    current = make_run(root)
    other = tmp_path / "external"
    other.mkdir()
    external = make_run(other, 8 * DAY)
    alias = root / external.name
    alias_root = tmp_path / "alias"
    CreateJunction(str(external), str(alias))
    CreateJunction(str(other), str(alias_root))
    try:
        retention.prune_desktop_runs(current)
        retention.prune_desktop_runs(alias_root / current.name)
        assert alias.is_junction() and alias_root.is_junction()
        assert (external / "launch-config.json").read_bytes() == b"{}"
    finally:
        alias.rmdir()
        alias_root.rmdir()
