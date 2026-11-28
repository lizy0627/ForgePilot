from importlib import import_module

import pytest

from forgepilot import tasks


@pytest.mark.parametrize(("name", "public_class"), [("host", "TaskHost"), ("service", "TaskService")])
def test_legacy_task_import_is_the_implementation_module(name, public_class):
    legacy = import_module(f"forgepilot.task_{name}")
    implementation = import_module(f"forgepilot.tasks.{name}")

    assert legacy is implementation
    task_class = getattr(tasks, public_class)
    assert getattr(legacy, public_class) is task_class
    assert task_class.__module__ == implementation.__name__
