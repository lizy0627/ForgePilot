"""Transient launcher files kept beside the desktop configuration or run logs."""
from contextlib import suppress
import json
import os
from pathlib import Path
import re
import stat
import time
from uuid import uuid4

from .errors import ForgePilotError
from .repository import is_link
from .workspace_safety import Guard


_TEMP_PREFIX = ".forgepilot-desktop-"
_HEX_ID = r"[0-9a-f]{32}"
DESKTOP_TEMPORARY_NAME = re.compile(rf"{re.escape(_TEMP_PREFIX)}{_HEX_ID}\.tmp")
_START_NAME = re.compile(rf"start-{_HEX_ID}\.(?:json|tmp)")
TEMPORARY_MAX_AGE = 24 * 60 * 60


def write_json(path: Path, value) -> None:
    """Publish a complete state file without sharing a staging name with other writers."""
    temporary = path.with_name(f"{_TEMP_PREFIX}{uuid4().hex}.tmp")
    stream = temporary.open("x", encoding="utf-8")
    try:
        with stream:
            stream.write(json.dumps(value, indent=2, ensure_ascii=False))
        # Windows readers briefly hold a non-share-delete handle.
        deadline = time.monotonic() + 2.0
        while True:
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    except BaseException:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def cleanup_stale_temporary(config: Path) -> None:
    """Sweep only obsolete launcher files while the owner holds the configuration lock."""
    config = config.absolute()
    cutoff = time.time() - TEMPORARY_MAX_AGE
    saving = re.compile(rf"{re.escape(config.name)}\.{_HEX_ID}\.tmp")
    # A custom --config may share a directory with unrelated applications.
    # Only the per-installation launcher directory owns the old generic names.
    local = os.environ.get("LOCALAPPDATA")
    dedicated = (local and config.parent.parent == Path(local) / "ForgePilot" / "launcher"
                 and re.fullmatch(r"[0-9A-F]{16}", config.parent.name))
    with suppress(ForgePilotError, OSError):
        with Guard(config.parent).protect() as directory:
            for path in directory.iterdir():
                if path == config:
                    continue
                if not (DESKTOP_TEMPORARY_NAME.fullmatch(path.name) or _START_NAME.fullmatch(path.name)
                        or saving.fullmatch(path.name)
                        or (dedicated and path.name in {"runtime.tmp", "restart-request.tmp"})):
                    continue
                with suppress(OSError):
                    info = path.lstat()
                    if (stat.S_ISREG(info.st_mode) and not is_link(info)
                            and info.st_nlink == 1 and info.st_mtime < cutoff):
                        path.unlink()
