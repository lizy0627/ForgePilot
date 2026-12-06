"""Run the real CMD/PowerShell entrypoints in an isolated source checkout."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import textwrap

import pytest


ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows launcher scripts")


@pytest.fixture
def source_tree(tmp_path):
    root = tmp_path / "源码 project & (launch)"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (root / "agent").mkdir()
    (root / "client/build/Release").mkdir(parents=True)
    (root / "client/build/Release/ForgePilotClient.exe").touch()
    for name in ("Start-ForgePilot.cmd", "Stop-ForgePilot.cmd", "Configure-ForgePilot.cmd", "Check-Model.cmd"):
        shutil.copyfile(ROOT / name, root / name)
    for name in ("Invoke-Desktop.cmd", "Invoke-Desktop.ps1"):
        shutil.copyfile(ROOT / "scripts" / name, scripts / name)

    # A tiny venv uses the installed test dependencies, without installs/downloads.
    seed = root / "seed.venv"
    (seed / "Scripts").mkdir(parents=True)
    shutil.copyfile(sys.executable, seed / "Scripts/python.exe")
    shutil.copyfile(Path(sys.prefix) / "pyvenv.cfg", seed / "pyvenv.cfg")
    site = seed / "Lib/site-packages"
    site.mkdir(parents=True)
    (site / "test-dependencies.pth").write_text(
        f'import site; site.addsitedir({sysconfig.get_path("purelib")!r})\n', encoding="utf-8")
    (scripts / "fixture_setup.py").write_text(textwrap.dedent("""\
        from pathlib import Path
        import shutil
        root = Path(__file__).resolve().parents[1]
        shutil.copytree(root / 'seed.venv', root / 'agent.venv', dirs_exist_ok=True)
        """), encoding="utf-8")
    (scripts / "Setup-Agent.cmd").write_text(
        '@echo off\necho setup>>"%~dp0..\\events.txt"\n'
        f'"{sys.executable}" -I "%~dp0fixture_setup.py"\nexit /b %errorlevel%\n', encoding="utf-8")
    (scripts / "Build-Client.cmd").write_text(
        '@echo off\necho build>>"%~dp0..\\events.txt"\n'
        'if defined FORGEPILOT_SCRIPT_TEST_BUILD_FAILURE exit /b 7\nexit /b 0\n', encoding="ascii")
    (root / "agent/desktop.py").write_text(textwrap.dedent("""\
        import json, os, sys
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        with (root / 'events.txt').open('a', encoding='utf-8') as events:
            events.write(json.dumps({'args': sys.argv[1:], 'prefix': sys.prefix,
                                     'cwd': os.getcwd(), 'qt_kit': os.environ.get('FORGEPILOT_QT_KIT')}) + '\\n')
        if sys.argv[1] == 'status':
            raise SystemExit(0 if os.environ.get('FORGEPILOT_SCRIPT_TEST_RUNNING') else 3)
        raise SystemExit(int(os.environ.get('FORGEPILOT_SCRIPT_TEST_EXIT', '0')))
        """), encoding="utf-8")

    def prepare(*, runtime=True):
        if runtime:
            shutil.copytree(seed, root / "agent.venv")
        return root

    return prepare


def entry(root, action="Start", *options, environment=None):
    # An invalid override must never divert the process owner from root agent.venv.
    env = {**os.environ, "FORGEPILOT_PYTHON": str(root / "wrong-python.exe"), **(environment or {})}
    name = "Check-Model.cmd" if action == "Check-Model" else f"{action}-ForgePilot.cmd"
    command = subprocess.list2cmdline([str(root / name), "-NoPause", *options])
    result = subprocess.run('cmd.exe /d /s /c "' + command + '"', cwd=root.parent, env=env, capture_output=True,
                            stdin=subprocess.DEVNULL, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    rows = (root / "events.txt").read_text(encoding="utf-8").splitlines() if (root / "events.txt").exists() else []
    events = [json.loads(row) if row.startswith("{") else row for row in rows]
    return result, events


def test_start_builds_current_source_in_own_venv_even_with_stale_frozen_binary(source_tree):
    root = source_tree()
    (root / "bin").mkdir()
    (root / "bin/ForgePilotAgent.exe").touch()
    config = root / "local 配置/config.json"
    result, events = entry(root, "Start", "-Config", str(config))
    assert result.returncode == 0, result.stdout + result.stderr
    assert [event if isinstance(event, str) else event["args"][0] for event in events] == ["status", "build", "desktop"]
    for event in (events[0], events[2]):
        assert Path(event["prefix"]) == root / "agent.venv"
        assert Path(event["cwd"]) == root
        assert event["args"][1:] == ["--config", str(config)]


def test_missing_runtime_is_prepared_before_build(source_tree):
    root = source_tree(runtime=False)
    result, events = entry(root)
    assert result.returncode == 0, result.stdout + result.stderr
    assert events[0] == "setup" and events[2] == "build" and events[3]["args"] == ["desktop"]


@pytest.mark.parametrize("options,environment", [
    (("-SkipBuild",), {}),
    ((), {"FORGEPILOT_SCRIPT_TEST_RUNNING": "1"}),
])
def test_quick_start_and_repeated_start_do_not_build(source_tree, options, environment):
    result, events = entry(source_tree(), "Start", *options, environment=environment)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [event["args"][0] for event in events] == ["status", "desktop"]


def test_build_failure_never_launches_backend(source_tree):
    result, events = entry(source_tree(), environment={"FORGEPILOT_SCRIPT_TEST_BUILD_FAILURE": "1"})
    assert result.returncode != 0
    assert events[-1] == "build" and len(events) == 2


def test_quick_start_passes_local_tool_settings_to_backend(source_tree):
    root = source_tree()
    (root / "scripts/local-env.cmd").write_text('@set "FORGEPILOT_QT_KIT=C:\\fixture-qt-kit"\n', encoding="ascii")
    result, events = entry(root, "Start", "-SkipBuild")
    assert result.returncode == 0, result.stdout + result.stderr
    assert events[-1]["qt_kit"] == "C:\\fixture-qt-kit"


def test_bad_local_settings_block_start_but_not_stop(source_tree):
    root = source_tree()
    (root / "scripts/local-env.cmd").write_text('@exit /b 6\n', encoding="ascii")
    result, events = entry(root)
    assert result.returncode != 0 and events == []
    result, events = entry(root, "Stop")
    assert result.returncode == 0 and events[0]["args"] == ["stop"]


@pytest.mark.parametrize("action,operation", [("Stop", "stop"), ("Configure", "configure"), ("Check-Model", "check-saved")])
def test_non_start_actions_skip_setup_build_and_preserve_exit_code(source_tree, action, operation):
    result, events = entry(source_tree(), action, environment={"FORGEPILOT_SCRIPT_TEST_EXIT": "9"})
    assert result.returncode == 9, result.stdout + result.stderr
    assert len(events) == 1 and events[0]["args"] == [operation]


def test_stop_with_missing_runtime_fails_without_installing_or_building(source_tree):
    result, events = entry(source_tree(runtime=False), "Stop")
    assert result.returncode != 0 and events == []
    assert b"Setup-Agent.cmd" in result.stdout


@pytest.fixture(scope="module")
def frozen_executable(tmp_path_factory):
    directory = tmp_path_factory.mktemp("frozen-entry-fixture")
    (directory / "compile.ps1").write_text("""\
$source = 'public class Fixture { public static int Main(string[] args) { System.Console.WriteLine("frozen:" + string.Join("|", args)); return 0; } }'
Add-Type -TypeDefinition $source -OutputType ConsoleApplication -OutputAssembly (Join-Path $PSScriptRoot 'Fixture.exe') -ErrorAction Stop
""", encoding="ascii")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                             str(directory / "compile.ps1")], capture_output=True, timeout=30,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stdout + result.stderr
    return directory / "Fixture.exe"


@pytest.mark.parametrize("action,operation", [("Start", "desktop"), ("Stop", "stop")])
def test_release_uses_bundled_executable_without_python_or_build(source_tree, frozen_executable, action, operation):
    root = source_tree(runtime=False)
    (root / "agent/desktop.py").unlink()
    if action == "Stop":
        (root / "client/build/Release/ForgePilotClient.exe").unlink()
    (root / "bin").mkdir()
    shutil.copyfile(frozen_executable, root / "bin/ForgePilotAgent.exe")
    result, events = entry(root, action)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"frozen:{operation}".encode() in result.stdout and events == []
