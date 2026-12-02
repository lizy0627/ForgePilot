"""A failed source configuration is evidence, never a successful test baseline."""
from dataclasses import replace
import json
from pathlib import Path
from uuid import uuid4

import pytest

from forgepilot.config_repair_validation import (
    capture_failure, original_failure, original_failure_at, remember_preset_failure, verify_repair,
)
from forgepilot.errors import ForgePilotError
from forgepilot.presets import BuildConfig, Presets, preview_mission_build
import test_validation_service
from test_validation_service import edit
from test_workspace_manager import git


validator_case = test_validation_service.validator_case


def setup_failure(case, *, trailer="bad(\n", change=lambda text: text, preset=None):
    manager, healthy_id, _, service, spec, _, _ = case
    source = Path(manager.record(healthy_id)["repository_path"])
    cmake = change((source / "CMakeLists.txt").read_text())
    (source / "CMakeLists.txt").write_text(cmake + trailer)
    if preset is not None:
        (source / "CMakePresets.json").write_text(preset)
    git(manager.git_executable, source, "add", "--all")
    git(manager.git_executable, source, "commit", "-qm", "broken source configuration")
    task = uuid4().hex[:12]
    root = Path(manager.create(source, task)["worktree_path"])
    config = BuildConfig(service.profile.cmake, service.profile.ctest, generator="Ninja", make_program=service.make_program)
    return manager, service, spec, task, root, config, cmake


def write(manager, task, path, text):
    manager.approve_plan(task, approved=True, expected=manager.inspect_task(task))
    with manager.writer(task, expected=manager.inspect_task(task)) as root:
        (root / path).write_text(text)
    manager.checkpoint_commit(task, kind="implementation", expected=manager.inspect_task(task))


@pytest.mark.asyncio
async def test_original_unbalanced_configuration_and_verified_repair(validator_case):
    manager, service, spec, original, _, config, good = setup_failure(validator_case)
    with pytest.raises(ForgePilotError, match="Execution baseline"):
        await service.capture(original, spec)
    failure = original_failure(service, original)
    assert failure["repairable"] and "Parse error" in failure["summary"]
    pre = failure["command"]
    assert service.read_log(original, pre["log_artifact_id"])["content"]["returncode"] == pre["exit_code"] != 0
    assert pre["executable"] == config.cmake and pre["stderr"] and pre["executed"]
    repair = uuid4().hex[:12]
    manager.create(manager.record(original)["repository_path"], repair)
    evidence = await capture_failure(service, repair, config, ".", original_task_id=original)
    assert evidence["command"] == pre and evidence["allowed_files"] == ["CMakeLists.txt"]
    assert evidence["test_protection"]["inventory_status"] == "unavailable"
    assert evidence["test_protection"]["static_names"] == ["public"]
    write(manager, repair, "CMakeLists.txt", good)
    result = await verify_repair(service, repair, config, evidence)
    assert result["status"] == "passed", result
    assert result["tests"] == {"names": ["public"], "passed": 1, "failed": 0, "skipped": 0}
    assert [c["phase"] for c in result["commands"]] == ["cmake_configure", "cmake_build", "ctest_inventory", "run_tests"]
    assert all(service.read_log(repair, c["log_artifact_id"])["content"]["returncode"] == 0 for c in result["commands"])
    assert result["changed_files"] == [{"path": "CMakeLists.txt", "before_sha256": evidence["pre_files"]["CMakeLists.txt"],
        "after_sha256": manager.inspect_task(repair).file_hashes["CMakeLists.txt"]}]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["zero", "removed_registration", "still_broken", "dynamic_unverified"])
async def test_post_repair_checks_fail_closed(validator_case, mode):
    def change(text):
        if mode == "zero":
            return text[:text.index("add_test")]
        if mode == "dynamic_unverified":
            return text.replace("add_test(NAME public", "set(actual public)\nadd_test(NAME ${actual}")
        return text
    manager, service, _, task, _, config, good = setup_failure(validator_case, change=change)
    evidence = await capture_failure(service, task, config, ".")
    candidate = good
    if mode == "removed_registration":
        candidate = good[:good.index("add_test")]
    elif mode == "still_broken":
        candidate += "STILL_BROKEN()\n"
    write(manager, task, "CMakeLists.txt", candidate)
    result = await verify_repair(service, task, config, evidence)
    assert result["status"] == "failed", result
    assert {"zero": "No tests", "removed_registration": "registration", "still_broken": "STILL_BROKEN",
            "dynamic_unverified": "trusted pre-repair inventory"}[mode] in result["summary"]


@pytest.mark.asyncio
async def test_missing_qt_does_not_offer_config_repair(validator_case):
    _, service, _, task, _, config, _ = setup_failure(validator_case,
        trailer="find_package(Qt6999 CONFIG REQUIRED)\n")
    evidence = await capture_failure(service, task, config, ".")
    assert "Qt6999" in evidence["summary"] and not evidence["repairable"]
    with pytest.raises(ForgePilotError, match="approval_stale"):
        await verify_repair(service, task, config, evidence)


@pytest.mark.asyncio
async def test_retry_archives_each_failure_and_proposes_from_latest(validator_case):
    manager, service, spec, original, _, config, _ = setup_failure(validator_case, trailer=(
        'if(NOT EXISTS "${CMAKE_BINARY_DIR}/sdk-ready")\n'
        "  find_package(Qt6999 CONFIG REQUIRED)\nendif()\n"
        "target_link_libraries(missing_target PRIVATE dependency)\n"))
    repair = uuid4().hex[:12]
    manager.create(manager.record(original)["repository_path"], repair)
    _, _, build = service._paths(original)
    marker = build / "sdk-ready"
    observations = []
    for has_sdk in (False, True, False):
        if has_sdk:
            marker.touch()
        elif marker.exists():
            marker.unlink()
        with pytest.raises(ForgePilotError, match="Execution baseline"):
            await service.capture(original, spec)
        current = original_failure(service, original)
        assert current["repairable"] is has_sdk
        assert ("missing_target" if has_sdk else "Qt6999") in current["summary"]
        proposal = await capture_failure(service, repair, config, ".", original_task_id=original)
        assert proposal["evidence_sha256"] == current["evidence_sha256"]
        assert proposal["command"] == current["command"]
        observations.append(current)
    assert len({item["evidence_sha256"] for item in observations}) == 3
    service.oracle = None
    with pytest.raises(ForgePilotError, match="Protected Oracle is not configured"):
        await service.capture(original, spec)
    assert original_failure(service, original) is None
    for original_record in observations:
        assert original_failure_at(service.guard, original, evidence_sha256=original_record["evidence_sha256"]) == original_record


@pytest.mark.asyncio
async def test_repaired_preset_resolves_actual_requested_selection(validator_case):
    manager, service, _, task, root, config, _ = setup_failure(validator_case, trailer="", preset="{")
    config = replace(config, generator=None, make_program=None, configure_preset="local", build_preset="local")
    unresolved = preview_mission_build(root, {}, config, cmake_source_dir=".").to_dict()
    remember_preset_failure(service, task, unresolved)
    first = original_failure(service, task)
    remember_preset_failure(service, task, unresolved)
    evidence = await capture_failure(service, task, config, ".", original_task_id=task)
    assert first["evidence_sha256"] != evidence["evidence_sha256"]
    assert evidence["phase"] == "preset_resolution" and not evidence["command"]["executed"]
    assert evidence["allowed_files"] == ["CMakePresets.json"] and evidence["selection"] is None
    fixed = {"version": 6, "configurePresets": [{"name": "local", "generator": "Ninja", "binaryDir": "${sourceDir}/out",
        "cacheVariables": {"CONFIGURATION_REPAIR_FLAG": "on"}}],
        "buildPresets": [{"name": "local", "configurePreset": "local"}]}
    write(manager, task, "CMakePresets.json", json.dumps(fixed))
    result = await verify_repair(service, task, config, evidence)
    assert result["status"] == "passed", result
    assert result["selection"]["configure_preset"] == "local"
    assert "-DCONFIGURATION_REPAIR_FLAG=on" in result["commands"][0]["args"]
    assert original_failure(service, task)["evidence_sha256"] == evidence["evidence_sha256"]
    assert original_failure_at(service.guard, task, evidence_sha256=first["evidence_sha256"]) == first


@pytest.mark.asyncio
async def test_repaired_preset_preserves_default_host_make_program(validator_case):
    manager, service, _, task, root, config, _ = setup_failure(validator_case, trailer="", preset="{")
    selection = preview_mission_build(root, {}, config, cmake_source_dir=".")
    assert config.make_program in dict(selection.tool_files)
    remember_preset_failure(service, task, selection.to_dict())
    evidence = await capture_failure(service, task, config, ".", original_task_id=task)
    write(manager, task, "CMakePresets.json", '{"version": 3}')
    result = await verify_repair(service, task, config, evidence)
    assert result["status"] == "passed", result
    assert result["selection"]["source"] == "default"
    assert tuple(map(tuple, result["selection"]["tool_files"])) == selection.tool_files


@pytest.mark.asyncio
async def test_dynamic_tests_require_prior_validated_repository_tree(validator_case):
    manager, service, spec, prior, root, config, good = setup_failure(validator_case, trailer="",
        change=lambda text: text.replace("add_test(NAME public", "set(actual public)\nadd_test(NAME ${actual}"))
    service.bind_build_selection(prior, Presets(root, {}).resolve_mission(config))
    await service.capture(prior, spec, require_oracle=False)
    case = (manager, prior, root, service, spec, None, service.guard.root)
    changes = edit(case)
    report = await service.validate(prior, spec, changes)
    assert report.status == "passed", report
    # The delivered squash has a new commit identity and the validated tree.
    source = Path(manager.record(prior)["repository_path"])
    (source / "source.cpp").write_bytes((root / "source.cpp").read_bytes())
    git(manager.git_executable, source, "add", "--all")
    git(manager.git_executable, source, "commit", "-qm", "deliver verified source")
    _, _, _, repair, _, _, _ = setup_failure(validator_case)
    evidence = await capture_failure(service, repair, config, ".")
    assert evidence["test_protection"]["trusted_source"] == prior
    assert evidence["test_protection"]["trusted_names"] == ["public"]
    write(manager, repair, "CMakeLists.txt", good)
    result = await verify_repair(service, repair, config, evidence)
    assert result["status"] == "passed", result


@pytest.mark.asyncio
async def test_nonexistent_project_subdirectory_can_be_repaired(validator_case):
    manager, service, _, task, _, config, good = setup_failure(validator_case, trailer="add_subdirectory(typo)\n")
    evidence = await capture_failure(service, task, config, ".")
    assert evidence["repairable"] and "not an existing" in evidence["summary"]
    write(manager, task, "CMakeLists.txt", good)
    result = await verify_repair(service, task, config, evidence)
    assert result["status"] == "passed", result


@pytest.mark.asyncio
@pytest.mark.parametrize("matches_tree", [True, False])
async def test_independent_inventory_is_bound_and_frozen_before_repair(validator_case, matches_tree):
    manager, service, _, task, root, config, good = setup_failure(validator_case,
        change=lambda text: text.replace("add_test(NAME public", "set(name public)\nadd_test(NAME ${name}"))
    tree = git(manager.git_executable, root, "rev-parse", "HEAD^{tree}").decode().strip()
    manifest = service.oracle.source_dir / "public-ctest-inventory.json"
    reference = {"version": 1, "git_tree": tree, "cmake_source_dir": ".", "public_ctest_names": ["public"]}
    manifest.write_text(json.dumps(reference if matches_tree else reference | {"git_tree": "0" * len(tree)}))
    evidence = await capture_failure(service, task, config, ".")
    assert bool(evidence["test_protection"]["trusted_names"]) == matches_tree
    # A replacement written after approval cannot supply or change pre-repair evidence.
    manifest.write_text(json.dumps(reference | {"public_ctest_names": ["late"]}))
    write(manager, task, "CMakeLists.txt", good)
    result = await verify_repair(service, task, config, evidence)
    assert result["status"] == ("passed" if matches_tree else "failed"), result["summary"]
