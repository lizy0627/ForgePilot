"""Drive Main.qml through four project starts and execute the delivered calculator."""
import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from uuid import uuid4

import httpx

from run_mission_tools_integration import ROOT, serve_app
from conftest import reply
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.api import create_app
from forgepilot.process import executable
from forgepilot.service_composition import DevelopmentConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.toolchain import ToolchainProfile
from forgepilot.validation import ValidationService
from forgepilot.workspace_manager import WorkspaceManager
from test_bootstrap_execution import CalculatorAnalysis, calculator_models
from test_workspace_manager import git


README = b"\xef\xbb\xbfMy project\r\n\r\nNotes without a final newline."
ENTRY = b"int main() { return 0; }\n"


class DesktopAnalysis(CalculatorAnalysis):
    async def chat(self, messages, tools=None):
        response = await super().chat(messages, tools)
        stage, _, _ = self.seen[-1]
        payload = json.loads(next(row["content"] for row in messages if row["role"] == "user"))
        if stage in {"structure", "tests"} and not payload.get("project_context"):
            return reply(json.dumps({"items": [{"evidence_id": "EV-1", "claim": "The existing CLI exits immediately",
                "reason": "The entry point returns zero", "confidence": 1.0, "path": "src/entry.cpp",
                "start_line": 1, "end_line": 1, "symbol": "main", "file_hash": sha256(ENTRY).hexdigest(),
                "source": "local_repository"}], "summary": "Add a calculator target and register a CTest."}),
                usage=response.usage)
        return response


def prepare(root, mode, git_exe):
    root.mkdir()
    if mode == "directory":
        return
    git(git_exe, root, "init", "-q", "-b", "user-branch")
    git(git_exe, root, "config", "user.name", "Desktop fixture")
    git(git_exe, root, "config", "user.email", "desktop@example.invalid")
    git(git_exe, root, "config", "core.autocrlf", "false")
    if mode == "existing":
        (root / "src").mkdir()
        (root / "src/entry.cpp").write_bytes(ENTRY)
        (root / "CMakeLists.txt").write_bytes(b"cmake_minimum_required(VERSION 3.24)\n"
            b"project(Existing LANGUAGES CXX)\nadd_executable(existing src/entry.cpp)\n")
    else:
        (root / "README.md").write_bytes(README)
        (root / ".gitignore").write_bytes(b"build/\n")
    git(git_exe, root, "add", "-A")
    if mode == "unborn":
        (root / "README.md").write_bytes(README + b" Working copy")
    else:
        git(git_exe, root, "commit", "-qm", "User baseline")


def scenario(parent, output):
    git_exe = executable(None, "git")
    manager = WorkspaceManager(parent / "workspace", git_executable=git_exe)
    store = SqliteEventStore(parent / "missions.sqlite", artifact_root=parent / "artifacts", workspace_backend=manager)
    providers, gateway, config = calculator_models()
    providers["analysis"] = DesktopAnalysis()
    validator = ValidationService(manager, ToolchainProfile(config.cmake, config.ctest), build_root=parent / "v",
        oracle=None, generator=config.generator, architecture=config.architecture)
    app = create_app(lambda _: None, store=store, git_executable=git_exe,
        development_config=lambda: DevelopmentConfig(executable(None, "rg"), git_exe, config),
        mission_factory=lambda events: DeliveryWorkflow(events, manager, gateway, validator=validator))
    confirms = []

    @app.middleware("http")
    async def observe_delivery(request, call_next):
        if request.method == "POST" and request.url.path.endswith("/delivery"):
            body = await request.json()
            if body.get("token"):
                confirms.append(body)
        return await call_next(request)

    try:
        with serve_app(app) as url, httpx.Client(base_url=url + "/api/v2/missions/", trust_env=False, timeout=60) as client:
            for mode in ("existing", "unborn", "starter", "directory"):
                root = parent / mode
                prepare(root, mode, git_exe)
                kit = Path(os.environ.get("FORGEPILOT_QT_KIT", "D:/Qt/6.8.3/msvc2022_64"))
                env = dict(os.environ, QT_QPA_PLATFORM="offscreen", FORGEPILOT_START_MODE=mode,
                    FORGEPILOT_START_URL=url, FORGEPILOT_START_REPO=str(root), FORGEPILOT_UI_OUTPUT=str(output),
                    PATH=str(kit / "bin") + os.pathsep + os.environ["PATH"])
                subprocess.run([ROOT / "client/build/Release/ForgePilotWorkflowQmlTests.exe",
                    "realWorkbenchProjectStart", "-o", str(output / (mode + "-qt.txt")) + ",txt", "-o", "-,txt"],
                    check=True, env=env, timeout=300)
                receipt = json.loads((output / (mode + ".json")).read_text(encoding="utf-8"))
                task = receipt["task_id"]
                mission = client.get(task).raise_for_status().json()
                if mode != "directory":
                    for _ in range(600):
                        if mission["status"] in {"awaiting_human", "failed", "retryable"}:
                            break
                        time.sleep(.1)
                        mission = client.get(task).raise_for_status().json()
                    assert mission["status"] == "awaiting_human", client.get(task + "/graph").json()
                    client.post(task + "/cancel", json={"expected_revision": mission["current_revision"]}).raise_for_status()
                    if mode == "existing":
                        assert mission["project_context"] is None
                    else:
                        data = README + (b" Working copy" if mode == "unborn" else b"")
                        hashes = mission["project_context"]["initial_file_hashes"]
                        assert hashes["README.md"] == sha256(data).hexdigest()
                        assert (root / "README.md").read_bytes() == data
                        assert git(git_exe, root, "symbolic-ref", "--short", "HEAD").strip() == b"user-branch"
                    if mode == "unborn":
                        assert not git(git_exe, root, "ls-tree", "-r", "HEAD")
                        assert git(git_exe, root, "show", ":README.md") == README
                    continue
                report = client.get(task + "/validation").raise_for_status().json()["latest"]["content"]
                assert report["tests_passed"] > 0 and report["status"] == "passed"
                commit = receipt["delivery"]["commit"]
                assert git(git_exe, root, "rev-parse", "HEAD").decode().strip() == commit
                assert not git(git_exe, root, "ls-tree", "-r", "HEAD^")
                assert git(git_exe, root, "rev-list", "--count", "HEAD").strip() == b"2"
                assert len(confirms) == 1
                replay = client.post(task + "/delivery", json=confirms[0])
                assert replay.status_code == 409 or (replay.is_success and replay.json()["delivery"]["commit"] == commit)
                assert git(git_exe, root, "rev-parse", "HEAD").decode().strip() == commit
                with store.locked_connection() as db:
                    assert db.execute("SELECT COUNT(*) FROM graph_events WHERE task_id=? AND event_type='workspace.delivered'",
                                      (task,)).fetchone()[0] == 1
                build = root / "build"
                subprocess.run([config.cmake, "-S", ".", "-B", build, "-G", config.generator, "-A", config.architecture],
                               cwd=root, check=True, timeout=90)
                subprocess.run([config.cmake, "--build", build, "--config", "Debug"], cwd=root, check=True, timeout=120)
                result = subprocess.run([build / "Debug/calculator.exe", "0.1", "0.2"], cwd=root,
                                        check=True, capture_output=True, text=True, timeout=10)
                assert result.stdout.strip() == "0.3"
                (output / "verification.json").write_text(json.dumps(dict(task_id=task, commit=commit,
                    tests_passed=report["tests_passed"], arguments=["0.1", "0.2"], stdout=result.stdout.strip(),
                    replay_status=replay.status_code), indent=2), encoding="utf-8")
    finally:
        asyncio.run(gateway.aclose())
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=ROOT / "logs/client-integration")
    output = parser.parse_args().output_root.resolve() / ("project-start-" + uuid4().hex[:12])
    output.mkdir(parents=True)
    print(f"Desktop project start evidence: {output}", flush=True)
    with tempfile.TemporaryDirectory(prefix="fp-new-") as temp:
        scenario(Path(temp), output)
