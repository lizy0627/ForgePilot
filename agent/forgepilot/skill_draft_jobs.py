"""Compatibility alias for :mod:`forgepilot.skills.jobs`."""
from importlib import import_module as _import_module
import sys as _sys

_sys.modules[__name__] = _import_module(".skills.jobs", __package__)
