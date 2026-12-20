"""Best-effort retention for the Windows launcher's own per-run directories."""

from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat
import time

from . import file_access
from .desktop_logs import LOG_BACKUPS
from .desktop_temporary import TEMPORARY_MAX_AGE
from .errors import ForgePilotError
from .repository import is_link
from .workspace_safety import Guard


MAX_RUNS = 10
MAX_AGE = 7 * 24 * 60 * 60
MAX_BYTES = 50 * 1024 * 1024
_RUN = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}")
_LOGS = {"backend.log", "client.log"}
_BACKUPS = {f"{log}.{i}" for log in _LOGS for i in range(1, LOG_BACKUPS + 1)}
_FILES = _LOGS | _BACKUPS | {"launch-config.json", "launch-config.tmp", "backend.ready"}


@dataclass
class _Run:
    path: Path
    started: float
    directory: os.stat_result
    files: dict[str, os.stat_result]


def _inspect(run: Path) -> _Run | None:
    """Reject foreign content, even if the directory name looks like a launch."""
    if not _RUN.fullmatch(run.name):
        return None
    started = datetime.strptime(run.name[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    directory = run.lstat()
    if is_link(directory) or not stat.S_ISDIR(directory.st_mode):
        return None
    files = {}
    for path in run.iterdir():
        if path.name not in _FILES:
            return None
        info = path.lstat()
        if (is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
            return None
        files[path.name] = info
    if "launch-config.json" not in files and set(files) != {"launch-config.tmp"}:
        return None
    return _Run(run, started.timestamp(), directory, files)


def _clean(guard: Guard, run: _Run, targets: set[str], remove: bool):
    """Acquire the entire run before deleting anything, including for legacy runs."""
    import msvcrt

    api = file_access.kernel()
    with guard.protect(run.path.name), ExitStack() as handles:
        if not os.path.samestat(run.directory, run.path.lstat()):
            return
        streams = {}
        for name in sorted(run.files, key=lambda name: name != "launch-config.json"):
            # DELETE | GENERIC_READ, SHARE_READ, OPEN_EXISTING, OPEN_REPARSE_POINT.
            # An active owner's open snapshot or an older backend's open log
            # denies this request. A sharing violation leaves every file intact.
            handle = file_access._open(api, run.path / name, 0x80010000, 1, 3, 0x00200000)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
            except BaseException:
                api.CloseHandle(handle)
                raise
            streams[name] = handles.enter_context(os.fdopen(fd, "rb", buffering=0))
            info = os.fstat(fd)
            if (not os.path.samestat(run.files[name], info) or is_link(info)
                    or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
                return
        if set(streams) != {path.name for path in run.path.iterdir()}:
            return
        # Keep the identifying snapshot until last if a filesystem error interrupts deletion.
        for name, stream in reversed(streams.items()):
            if remove or name in targets:
                file_access.delete_open_file(stream)
    if remove:
        run.path.rmdir()  # Never descend into a new child or recursively delete a tree.


def prune_desktop_runs(current: Path) -> None:
    """Prefer the current run, then recent diagnostics, within count and byte limits."""
    if os.name != "nt":
        return
    now = time.time()
    with suppress(OSError, ForgePilotError):
        guard = Guard(current.parent)
        with guard.protect() as root:
            runs = []
            for path in root.iterdir():
                with suppress(OSError, ValueError):
                    run = _inspect(path)
                    if run is not None:
                        runs.append(run)

            runs.sort(key=lambda r: (r.path == current, r.started, r.directory.st_birthtime_ns), reverse=True)
            count = size = 0
            for run in runs:
                targets = {"backend.ready"}.intersection(run.files)
                temporary = run.files.get("launch-config.tmp")
                if temporary and temporary.st_mtime < now - TEMPORARY_MAX_AGE:
                    targets.add("launch-config.tmp")
                total = sum(info.st_size for info in run.files.values())
                remove = run.path != current and (
                    run.started < now - MAX_AGE or count >= MAX_RUNS or size + total > MAX_BYTES
                    or targets == run.files.keys()
                )
                if not remove:
                    count += 1
                    size += total
                if run.path != current and (remove or targets):
                    with suppress(OSError, ForgePilotError):
                        _clean(guard, run, targets, remove)
