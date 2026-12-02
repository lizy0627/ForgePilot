"""Revision-bound decisions and restart of an approved configuration repair."""
import asyncio
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import shutil
from threading import Event
from types import SimpleNamespace

import pytest

from forgepilot.api import create_app
from forgepilot.errors import ForgePilotError
from forgepilot.missions import build_repair, build_repair_plan
from forgepilot.orchestration.models import FailureKind, NodeResult, NodeStatus
from forgepilot.presets import BuildConfig
from forgepilot.security import Redactor
from forgepilot.service_composition import DevelopmentConfig
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.toolchain import ToolchainProfile
from forgepilot.validation import ProtectedOracle, ValidationService
from forgepilot.workspace_manager import WorkspaceManager
from test_mission_service import ControlledWorkflow, create, decision, settled
import test_workspace_manager
from test_workspace_manager import git


committed_repo = test_workspace_manager.committed_repo


BROKEN = '''cmake_minimum_required(VERSION 3.24)
project(Before LANGUAGES NONE)
enable_testing()
add_test(NAME public COMMAND "${CMAKE_COMMAND}" -E true)
broken_config()
'''


def test_interrupted_batch_accepts_only_approved_preimages_or_postimages(tmp_path, git_exe, committed_repo, monkeypatch):
    from forgepilot import file_access

    for path in ("CMakeLists.txt", "rules.cmake"):
        (committed_repo / path).write_bytes(b"# before\n")
    git(git_exe, committed_repo, "add", "--all")
    git(git_exe, committed_repo, "commit", "-qm", "two build files")
    workspace = WorkspaceManager(tmp_path / "manager", git_executable=git_exe)
    record = workspace.create(committed_repo, "repair")
    root = Path(record["worktree_path"])
    args = dict(base_head=record["base_ref"], base_files=record["expected_files"],
                replacements={"CMakeLists.txt": "# after\n", "rules.cmake": "# approved\n"}, checkpoint_id="config-1")
    replace_bytes = file_access.atomic_replace

    def interrupt(*args, **kwargs):
        replace_bytes(*args, **kwargs)
        raise RuntimeError("injected stop after atomic replacement")

    with monkeypatch.context() as scoped:
        scoped.setattr(file_access, "atomic_replace", interrupt)
        with pytest.raises(RuntimeError, match="injected stop"):
            workspace.apply_build_repair("repair", **args, resume=False)
    assert (root / "CMakeLists.txt").read_bytes() == b"# after\n"
    (root / "rules.cmake").write_bytes(b"# unknown\n")
    with pytest.raises(ForgePilotError, match="workspace_changed"):
        workspace.apply_build_repair("repair", **args, resume=True)
    assert (root / "rules.cmake").read_bytes() == b"# unknown\n"
    (root / "rules.cmake").write_bytes(b"# before\n")
    completed = workspace.apply_build_repair("repair", **args, resume=True)
    assert (root / "rules.cmake").read_bytes() == b"# approved\n"
    assert completed == workspace.apply_build_repair("repair", **args, resume=True)


async def start(tmp_path, git_exe):
    ninja = shutil.which("ninja")
    config = BuildConfig(shutil.which("cmake"), shutil.which("ctest"), generator="Ninja" if ninja else None,
                         make_program=ninja, configuration="Debug")
    store = SqliteEventStore(tmp_path / "repair.db", artifact_root=tmp_path / "artifacts")
    workspace = WorkspaceManager(store.artifacts.root / "mission-workspaces", git_executable=git_exe)
    oracle = tmp_path / "oracle"
    oracle.mkdir(exist_ok=True)

    class Workflow(ControlledWorkflow):
        def load_frozen_graph(self, tid):
            graph = super().load_frozen_graph(tid)
            return replace(graph, nodes=(*graph.nodes[:-1], replace(graph.nodes[-1], node_id="baseline_capture")))

        def finish(self, context):
            run = self.events.missions.get_graph_run(context.task_id)
            spec = self.events.artifacts.get(run["task_spec_artifact_id"]).content
            probe = self.validator.capture(context.task_id, spec)
            try:
                asyncio.run_coroutine_threadsafe(probe, self._loop).result()
            except ForgePilotError as exc:
                if exc.code != "validation_infrastructure":
                    raise
                return NodeResult(NodeStatus.RETRYABLE, failure_kind=FailureKind.BUILD_CONFIGURATION,
                                  error_summary=exc.code)
            return NodeResult(NodeStatus.SUCCEEDED)

    def factory(events):
        workflow = Workflow(events, workspace)
        workflow.validator = ValidationService(workspace, ToolchainProfile(config.cmake, config.ctest, "windows-msvc-qt6"),
            build_root=workspace.root / "validation", oracle=ProtectedOracle(oracle))
        workflow.gateway = SimpleNamespace(redactor=Redactor())
        return workflow

    app = create_app(lambda trace: None, store=store, mission_factory=factory,
                     development_config=lambda: DevelopmentConfig(shutil.which("rg"), git_exe, config))
    tasks, missions = app.state.task_host, app.state.mission_host
    await tasks.start()
    return tasks, missions


async def propose(missions, root, git_exe, monkeypatch, *, cmake=BROKEN):
    (root / "CMakeLists.txt").write_bytes(cmake.encode())
    git(git_exe, root, "add", "CMakeLists.txt")
    git(git_exe, root, "commit", "-qm", "broken configure")
    tid = (await create(missions, root))["task_id"]
    await missions.approve(tid, **decision(await settled(missions, tid)))
    for _ in range(500):
        failure = build_repair.detail(missions, tid)
        if missions.get(tid)["status"] in {"retryable", "failed"} and tid not in missions._running:
            break
        await asyncio.sleep(.05)
    assert failure["status"] == "available", (missions.graph(tid)["nodes"][-1], failure)

    async def edits(*args):
        return build_repair_plan.Edits(edits=[build_repair_plan.Edit(
            path="CMakeLists.txt", old_text="broken_config()", new_text="# restored")])
    monkeypatch.setattr(build_repair_plan, "propose_edits", edits)
    pending = await build_repair.control(missions, tid, action="propose", expected_revision=failure["revision"])
    assert pending["status"] == "pending"
    return tid, pending, {"expected_revision": pending["revision"], "plan_hash": pending["plan_hash"],
                          "scope_hash": pending["scope_hash"]}


@pytest.mark.asyncio
async def test_decline_and_stale_or_mismatched_grant_do_not_write(tmp_path, git_exe, committed_repo, monkeypatch):
    tasks, missions = await start(tmp_path, git_exe)
    try:
        tid, pending, grant = await propose(missions, committed_repo, git_exe, monkeypatch)
        _, state = build_repair._read(missions, tid)
        workspace = missions._workflow(tid).workspace
        before = workspace.inspect_task(state["repair_id"])
        for changed, code in [({"expected_revision": pending["revision"] - 1}, "mission_revision_conflict"),
                              ({"scope_hash": "0" * 64}, "mission_approval_conflict"),
                              ({"plan_hash": "1" * 64}, "mission_approval_conflict")]:
            with pytest.raises(ForgePilotError, match=code):
                await build_repair.control(missions, tid, action="approve", **(grant | changed))
        config_file = Path(workspace.record(state["repair_id"])["worktree_path"]) / "CMakeLists.txt"
        config_file.write_bytes(b"# external edit\n")
        with pytest.raises(ForgePilotError, match="workspace_changed"):
            await build_repair.control(missions, tid, action="approve", **grant)
        assert config_file.read_bytes() == b"# external edit\n"
        config_file.write_bytes(BROKEN.encode())
        responses = await asyncio.gather(*[build_repair.control(missions, tid, action="reject", **grant)
                                           for _ in range(2)], return_exceptions=True)
        assert sum(isinstance(item, ForgePilotError) for item in responses) == 1
        assert build_repair.detail(missions, tid)["status"] == "rejected"
        assert (committed_repo / "CMakeLists.txt").read_bytes() == BROKEN.encode()
        discarded = workspace.record(state["repair_id"])
        assert discarded["status"] == "abandoned" and discarded["head_commit"] == before.head_commit
    finally:
        await missions.close()
        await tasks.close()
        tasks.store.close()


@pytest.mark.asyncio
async def test_retry_missing_sdk_replaces_expired_proposal_in_failure_detail(tmp_path, git_exe, committed_repo, monkeypatch):
    tasks, missions = await start(tmp_path, git_exe)
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    package = sdk / "FixtureSDKConfig.cmake"
    package.write_text("# installed SDK\n", encoding="utf-8")
    lookup = f'find_package(FixtureSDK CONFIG REQUIRED PATHS "{sdk.as_posix()}" NO_DEFAULT_PATH)'
    try:
        tid, pending, grant = await propose(missions, committed_repo, git_exe, monkeypatch,
                                          cmake=BROKEN.replace("broken_config()", lookup + "\nbroken_config()"))
        old = pending["evidence"]
        assert old["repairable"] and "broken_config" in old["summary"]
        package.unlink()
        await missions.retry(tid, expected_revision=pending["revision"], node_id="baseline_capture")
        for _ in range(500):
            if missions.get(tid)["status"] == "retryable" and tid not in missions._running:
                break
            await asyncio.sleep(.05)
        current = build_repair.detail(missions, tid)
        assert current["status"] == "unavailable"
        assert current["evidence"]["repairable"] is False and "FixtureSDK" in current["evidence"]["summary"]
        assert current["evidence"]["command"]["log_artifact_id"] != old["command"]["log_artifact_id"]
        assert current["evidence"]["evidence_sha256"] != old["evidence_sha256"]
        assert current["patch"] == "" and current["allowed_files"] == current["validation_steps"] == []
        assert current["plan_hash"] is current["scope_hash"] is None
        with pytest.raises(ForgePilotError, match="mission_approval_conflict"):
            await build_repair.control(missions, tid, action="approve", **(grant | {"expected_revision": current["revision"]}))
    finally:
        await missions.close()
        await tasks.close()
        tasks.store.close()


@pytest.mark.asyncio
async def test_restart_after_patch_resumes_exact_checkpoint(tmp_path, git_exe, committed_repo, monkeypatch):
    tasks, missions = await start(tmp_path, git_exe)
    entered = Event()
    async def pause(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    try:
        tid, _, grant = await propose(missions, committed_repo, git_exe, monkeypatch)
        with monkeypatch.context() as scoped:
            scoped.setattr(build_repair, "verify_repair", pause)
            await build_repair.control(missions, tid, action="approve", **grant)
            assert await asyncio.to_thread(entered.wait, 30), build_repair.detail(missions, tid)
            _, state = build_repair._read(missions, tid)
            before = missions._workflow(tid).workspace.inspect_task(state["repair_id"])
            await missions.close()
    finally:
        await missions.close()
        await tasks.close()
        tasks.store.close()

    tasks, missions = await start(tmp_path, git_exe)
    try:
        restored = build_repair.detail(missions, tid)
        assert restored["status"] == "interrupted"
        await build_repair.control(missions, tid, action="resume", **(grant | {"expected_revision": restored["revision"]}))
        for _ in range(500):
            result = build_repair.detail(missions, tid)
            if result["status"] != "running":
                break
            await asyncio.sleep(.05)
        assert result["status"] == "verified", result
        assert result["result"]["head_commit"] == before.head_commit
        assert result["result"]["tests"]["names"] == ["public"]
        workspace = missions._workflow(tid).workspace
        relative = Path(result["result"]["patch_path"]).relative_to(workspace.root).as_posix()
        patch = workspace.guard.read(relative)
        assert sha256(patch).hexdigest() == result["result"]["patch_sha256"]
        assert b"-broken_config()" in patch
        assert (committed_repo / "CMakeLists.txt").read_bytes() == BROKEN.encode()
    finally:
        await missions.close()
        await tasks.close()
        tasks.store.close()
