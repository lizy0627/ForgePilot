"""Locate Qt integration executables in the selected Release build."""
import os
from pathlib import Path


def qt_test_binary(name):
    default = Path(__file__).resolve().parents[1] / "build/Release"
    return Path(os.environ.get("FORGEPILOT_QT_TEST_BIN_DIR", default)) / name
