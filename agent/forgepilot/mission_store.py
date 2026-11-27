"""Compatibility alias for :mod:`forgepilot.adapters.sqlite.mission_store`."""
from importlib import import_module as _import_module
import sys as _sys

_sys.modules[__name__] = _import_module("forgepilot.adapters.sqlite.mission_store")
