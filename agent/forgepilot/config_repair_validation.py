"""Host-owned pre-change evidence and clean build checks for configuration repair."""
import asyncio
from collections import Counter
from contextlib import contextmanager, ExitStack
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .artifacts.canonical import content_sha256
from .build import BuildPipeline
from .build_process import build_environment
from .errors import ForgePilotError
from .integrity import (IntegrityMonitor, _ASSERTION, _canonical, _cmake_commands, _CMAKE_FLOW, _CMAKE_PROTECTED,
                        _comments, _is_cmake, _SUPPRESSION, _text, _TEXT_SUFFIXES, is_test_path)
from .mission_events import safe_event_data
from .path_identity import path_key, path_within, same_path
from .presets import MissionBuildSelection, Presets, PresetSyntaxError, _config_hash, _freeze_tools, cmake_source_path
from .repository import Repository
from .validation import _CMAKE_ERROR, _CMAKE_LANGUAGE_ERROR, _Failure, classify_command
from .workspace_safety import Guard, _exists, validate_relative


def _record_command(service, task_id, phase, command, result):
    data = safe_event_data(service.redactor, asdict(result))
    sink = service.log_sink or service._store_log
    log = sink(task_id, phase, data)
    output = data["stderr"].strip() or data["stdout"].strip() or result.status
    return {**service.redactor.data(command.review()), "phase": phase, "executed": True,
            "status": result.status, "exit_code": result.returncode,
            "stdout": data["stdout"], "stderr": data["stderr"], "duration_ms": result.duration_ms,
            "output_summary": output[:8192], "log_artifact_id": log, "task_id": task_id}


def original_failure(service, task_id):
    return original_failure_at(service.guard, task_id)


def original_failure_at(guard, task_id, *, evidence_sha256=None):
    """Read the latest pre-repair observation, or the exact one frozen by a proposal."""
    if "/" in validate_relative(task_id):
        raise ForgePilotError("workspace_identity", "Expected a task identifier")
    latest = task_id + "/configure-failures/latest"
    if evidence_sha256 is None and _exists(guard.path(latest, missing=True)):
        evidence_sha256 = guard.read(latest, max_bytes=64).decode("ascii")
        if evidence_sha256 == "unobserved":
            return None
    name = task_id + "/configure-failure.json"  # Historical single-observation format.
    if evidence_sha256 is not None:
        if not re.fullmatch(r"[a-f0-9]{64}", evidence_sha256):
            raise ForgePilotError("validation_policy", "Invalid configuration failure evidence hash")
        archive = task_id + "/configure-failures/" + evidence_sha256 + ".json"
        if _exists(guard.path(archive, missing=True)):
            name = archive
    if not _exists(guard.path(name, missing=True)):
        return None
    saved = json.loads(guard.read(name, max_bytes=16_777_216))
    digest = content_sha256(saved)
    if saved["task_id"] != task_id or (evidence_sha256 is not None and digest != evidence_sha256):
        raise ForgePilotError("validation_policy", "Configuration failure identity or hash differs from its record")
    return {**saved, "evidence_sha256": digest}


def start_baseline_capture(service, task_id):
    """A retry without a trustworthy result cannot offer the preceding diagnosis."""
    folder = task_id + "/configure-failures"
    latest = folder + "/latest"
    if (_exists(service.guard.path(latest, missing=True))
            or _exists(service.guard.path(task_id + "/configure-failure.json", missing=True))):
        service.guard.mkdir(folder)
        service.guard.write(latest, b"unobserved")


def _save_original(service, task_id, failure, *, current):
    digest = content_sha256(failure)
    folder = task_id + "/configure-failures"
    service.guard.mkdir(folder)
    name = folder + "/" + digest + ".json"
    try:
        service.guard.write(name, json.dumps(failure, ensure_ascii=False).encode(), overwrite=False)
    except ForgePilotError:
        if original_failure_at(service.guard, task_id, evidence_sha256=digest) is None:
            raise
    if current:
        service.guard.write(folder + "/latest", digest.encode("ascii"))
    return {**failure, "evidence_sha256": digest}


_PROJECT_ERROR = re.compile(
    r"Cannot specify (?:link libraries|include directories|compile definitions|compile options|sources) for target\b|"
    r"(?:add_library|add_executable|add_custom_target) cannot create target\b", re.I)
_MISSING_PROJECT_INPUT = re.compile(
    r'add_subdirectory given source "([^"]+)" which is not an existing directory\b|Cannot find source file:\s+(.+)', re.I)


def remember_failure(service, task_id, expected, selection, phase, command, result, *, current=True):
    record = _record_command(service, task_id, phase, command, result)
    workspace = service.workspace.record(task_id)
    root = Path(workspace["worktree_path"])
    files = dict(expected.file_hashes)
    paths = {path_key(str(root / path)): path for path in files if _is_cmake(path)}
    diagnosis = fault = None
    for match in _CMAKE_ERROR.finditer(result.stderr):
        path = paths.get(path_key(os.path.normpath(command.cwd / match["file"])))
        body = " ".join(match["body"].split())
        missing = _MISSING_PROJECT_INPUT.match(body)
        local_input = missing and path_within(os.path.normpath(command.cwd / (missing[1] or missing[2])), root)
        if path and (_CMAKE_LANGUAGE_ERROR.match(body) or _PROJECT_ERROR.match(body) or local_input):
            diagnosis = match.group().strip()
            fault = (path, match["command"], int(match["line"]))
            break
    directory = selection.cmake_source_dir if selection else "."
    protection = _test_protection(root, directory, fault=fault)
    _attach_history(service, workspace, expected, directory,
                    selection.trusted_config_sha256 if selection else None, protection)
    if expected != service._workspace_check(task_id):
        raise ForgePilotError("workspace_changed", "Source changed during the failed baseline configuration")
    saved = {"task_id": task_id, "head_commit": expected.head_commit, "file_hashes": dict(expected.file_hashes),
             "toolchain_profile": service.profile.profile_id, "cmake_source_dir": directory, "test_protection": protection,
             "fault_path": fault[0] if fault else None,
             "selection": service.redactor.data(selection.to_dict()) if selection else None,
             "phase": phase, "command": record, "summary": service.redactor.text(diagnosis)[:8192] if diagnosis
                else record["output_summary"],
             "repairable": (phase == "cmake_configure" and
                classify_command(result, phase, configure_diagnostic=diagnosis) == "code_failure")}
    return _save_original(service, task_id, saved, current=current)


def _history_path(record, directory, config_key, files):
    # A different checkout of the same repository can use this inventory only
    # when its non-configuration inputs and host selection still match.
    non_build = {p: h for p, h in files.items() if is_test_path(p) or
                 (not _is_cmake(p) and Path(p).name not in {"CMakePresets.json", "CMakeUserPresets.json"})}
    key = content_sha256([record["repository_path"], directory, config_key, non_build])
    return "ctest-history/" + key + ".json"


def remember_inventory(service, record, selection, expected, names, logs):
    if selection is None or not names:
        return
    name = _history_path(record, selection.cmake_source_dir,
                         selection.trusted_config_sha256, expected.file_hashes)
    service.guard.mkdir("ctest-history")
    service.guard.write(name, json.dumps({"head_commit": expected.head_commit, "task_id": record["task_id"],
        "names": list(names), "log_artifact_ids": list(logs)}, ensure_ascii=False).encode())


def _test_protection(root, source_dir, *, fault=None):
    scan = IntegrityMonitor(Repository(root, ""))._scan()
    tests, registrations, names, suppressions, incomplete = {}, [], [], [], []
    dynamic = False
    for path, data in scan.items():
        text = _text(data)
        if is_test_path(path) or (text and not _is_cmake(path) and Path(path).suffix.lower() in _TEXT_SUFFIXES
                and (_ASSERTION.search(text) or re.search(r"(?m)^\s*assert\s+", text))):
            tests[path] = sha256(data).hexdigest()
        if not _is_cmake(path) or not text:
            continue
        unbalanced = []
        commands = _cmake_commands(text, unbalanced=unbalanced)
        if unbalanced:
            incomplete.append(path)
        if any(name is None or "test" in name or "discover" in name or name == "cmake_language" for name in unbalanced):
            dynamic = True
        suppressions.extend([path, item.group().casefold()] for item in
                            _SUPPRESSION.finditer(_comments(text, cmake=True)))
        for command, body, line in commands:
            discovery = (command == "cmake_language" or command.endswith(("_add_test", "_add_tests", "_discover_tests")))
            if command not in _CMAKE_PROTECTED and not discovery:
                continue
            if command == "add_subdirectory" and (path, command, line) == fault:
                # The diagnosed nonexistent directory registered no tests.
                continue
            registrations.append([path, command, content_sha256(_canonical(body))])
            if source_dir != "." and not path.startswith(source_dir + "/"):
                continue
            if command == "add_test":
                match = re.match(r'\s*(?:NAME\s+)?(?:"([^"]+)"|([^\s"]+))', body, re.I)
                name = (match.group(1) or match.group(2)) if match else None
                if name and not any(symbol in name for symbol in "$;\\"):
                    names.append(name)
                else:
                    dynamic = True
            elif discovery:
                dynamic = True
    return {"inventory_status": "unavailable", "static_names": sorted(set(names)), "test_files": tests,
            "incomplete_cmake_files": sorted(incomplete),
            "registrations": sorted(registrations), "suppressions": sorted(suppressions),
            "dynamic": dynamic, "trusted_names": [], "trusted_source": None}


def _resolve(service, config, directory, root):
    if not same_path(config.cmake, service.profile.cmake) or not same_path(config.ctest, service.profile.ctest):
        raise ForgePilotError("build_selection_changed", "Repair must use the approved host CMake and CTest")
    return Presets(root, build_environment(), cmake_source_dir=directory).resolve_mission(config)


def _preset_file(path):
    return Path(path).name in {"CMakePresets.json", "CMakeUserPresets.json"}


def _preset_failure(service, task_id, source, error):
    error = service.redactor.data(error)
    summary = error["message"]
    return {"phase": "preset_resolution", "summary": summary, "repairable": error["code"] == "preset_invalid",
            "command": {"phase": "preset_resolution", "executed": False, "task_id": task_id, "cwd": str(source),
                        "status": "failed", "exit_code": None, "args": [], "output_summary": summary,
                        "log_artifact_id": service._store_log(task_id, "preset_resolution", error)}}


def remember_preset_failure(service, task_id, selection_dict):
    record, root, _ = service._paths(task_id)
    start_baseline_capture(service, task_id)
    before = service._workspace_check(task_id)
    selection = MissionBuildSelection.from_dict(selection_dict)
    source = selection.verify(root)
    selection.verify_tools(service.profile.cmake, service.profile.ctest)
    if selection.source != "unresolved":
        raise ForgePilotError("validation_policy", "Expected a failed preset preview")
    failure = _preset_failure(service, task_id, source, asdict(selection.error))
    protected = _test_protection(root, selection.cmake_source_dir)
    _attach_history(service, record, before, selection.cmake_source_dir, selection.trusted_config_sha256, protected)
    if before != service._workspace_check(task_id):
        raise ForgePilotError("workspace_changed", "Source changed during preset failure inspection")
    failure.update(task_id=task_id, head_commit=before.head_commit, file_hashes=dict(before.file_hashes),
                   toolchain_profile=service.profile.profile_id, cmake_source_dir=selection.cmake_source_dir,
                   selection=service.redactor.data(selection.to_dict()), test_protection=protected,
                   fault_path=selection.error.path)
    _save_original(service, task_id, failure, current=True)


@contextmanager
def _fresh_build(service):
    # Keep generated MSBuild compiler probes below the Windows path limit;
    # mkdtemp atomically reserves a fresh directory even on concurrent retries.
    with service.guard.protect() as root:
        with TemporaryDirectory(prefix="r", dir=root, ignore_cleanup_errors=True) as directory:
            with Guard(directory).protect() as build:
                yield build


def _attach_history(service, record, before, directory, config_key, protection):
    # An operator can supply the expected public names for a first-time
    # project in the host's independent acceptance directory.
    if _attach_acceptance_inventory(service, record, before, directory, protection):
        return
    if config_key is None:
        return
    history = _history_path(record, directory, config_key, before.file_hashes)
    if not _exists(service.guard.path(history, missing=True)):
        return
    saved = json.loads(service.guard.read(history))
    with service.workspace._operation(record["task_id"]) as state:
        git = service.workspace._git(state)
        ancestor = git.run(["merge-base", "--is-ancestor", saved["head_commit"], before.head_commit], allowed=(0, 1))
        # A delivered squash has a different commit ID and the same tree.
        trusted_tree = git.run(["rev-parse", "--verify", saved["head_commit"] + "^{tree}"]).stdout.strip()
        trees = git.run(["log", "-64", "--format=%T", before.head_commit]).stdout.splitlines()
    if ancestor.returncode == 0 or trusted_tree in trees:
        protection.update(trusted_names=saved["names"], trusted_source=saved["task_id"],
                          reference_head_commit=saved["head_commit"], reference_sha256=content_sha256(saved),
                          reference_log_artifact_ids=saved.get("log_artifact_ids", []))


def _attach_acceptance_inventory(service, record, before, directory, protection):
    if service.oracle is None:
        return False
    root = Path(service.oracle.source_dir)
    for excluded_root in (record["repository_path"], record["worktree_path"], service.workspace.root, service.guard.root):
        if path_within(root, excluded_root) or path_within(excluded_root, root):
            return False
    try:
        guard = Guard(root)
        name = "public-ctest-inventory.json"
        if not _exists(guard.path(name, missing=True)):
            return False
        data = guard.read(name, max_bytes=1_048_576)
        reference = json.loads(data)
        if (not isinstance(reference, dict) or type(reference.get("version")) is not int
                or reference["version"] != 1 or reference.get("cmake_source_dir") != directory):
            return False
        with service.workspace._operation(record["task_id"]) as state:
            tree = service.workspace._git(state).run(
                ["rev-parse", "--verify", before.head_commit + "^{tree}"]).stdout.decode().strip()
        if reference.get("git_tree") != tree:
            return False
        names = IntegrityMonitor._names(reference["public_ctest_names"])
        if not names:
            return False
    except (KeyError, ValueError, TypeError, RecursionError, OSError, ForgePilotError):
        return False
    protection.update(trusted_names=list(names), trusted_source="independent_acceptance",
                      reference_sha256=sha256(data).hexdigest(), reference_git_tree=tree)
    return True


async def capture_failure(service, task_id, config, cmake_source_dir, paths=(), *, original_task_id=None,
                          preset_error=None, is_cancelled=lambda: False):
    record, root, _ = service._paths(task_id)
    before = service._workspace_check(task_id)
    files = dict(before.file_hashes)
    source = cmake_source_path(root, cmake_source_dir)
    selection = None
    failure = original_failure(service, original_task_id) if original_task_id else None
    if failure and (not same_path(service.workspace.record(original_task_id)["repository_path"], record["repository_path"])
                    or failure["file_hashes"] != files or failure["cmake_source_dir"] != cmake_source_dir
                    or failure["toolchain_profile"] != service.profile.profile_id
                    or (failure["selection"] and failure["selection"]["trusted_config_sha256"] != _config_hash(config))):
        raise ForgePilotError("baseline_changed", "Original failed configure belongs to a different source baseline")
    try:
        selection = _resolve(service, config, cmake_source_dir, root)
    except ForgePilotError as exc:
        if not exc.code.startswith("preset_"):
            raise
        # Admission can fail before any program launches. Record the exact
        # parser operation and its actual log, with no invented process result.
        if isinstance(exc, PresetSyntaxError):
            actual = {"code": exc.code, "message": exc.message, "path": exc.path, "file_sha256": exc.file_sha256}
            if preset_error and any(preset_error.get(k) != actual[k] for k in ("code", "path", "file_sha256")):
                raise ForgePilotError("baseline_changed", "Damaged preset differs from original preview")
            preset_error = preset_error or actual
        if failure is None:
            failure = _preset_failure(service, task_id, source, preset_error or {"code": exc.code, "message": exc.message})
            failure["repairable"] = isinstance(exc, PresetSyntaxError)
    if failure is None:
        with _fresh_build(service) as build:
            command = service._command("cmake_configure", service._values(root, build), selection=selection)
            result = await service._run(command, is_cancelled)
        if result.status == "cancelled":
            raise asyncio.CancelledError()
        if result.status == "succeeded":
            raise ForgePilotError("configuration_healthy", "The selected source already configures successfully")
        failure = remember_failure(service, task_id, before, selection, "cmake_configure", command, result, current=False)
    candidates = [path for path in files if _is_cmake(path) or _preset_file(path)]
    if preset_error and preset_error.get("path") in files:
        candidates.append(preset_error["path"])
    if failure["phase"] == "preset_resolution":
        defaults = [preset_error["path"]] if preset_error and preset_error.get("path") in candidates else [
            p for p in candidates if _preset_file(p) and (root / p).parent == source]
    else:
        defaults = [failure["fault_path"]] if failure.get("fault_path") else []
    scope = sorted(set(paths or defaults))
    if any(validate_relative(p) not in candidates for p in scope):
        raise ForgePilotError("workspace_scope", "Repair scope must name exact existing build configuration files")
    protection = failure.get("test_protection")
    if protection is None:
        protection = _test_protection(root, cmake_source_dir)
        _attach_history(service, record, before, cmake_source_dir, _config_hash(config), protection)
    if service._workspace_check(task_id) != before:
        raise ForgePilotError("workspace_changed", "Workspace changed while examining its failing configuration")
    if "evidence_sha256" not in failure:
        failure.update(task_id=task_id, head_commit=before.head_commit, file_hashes=files,
                       toolchain_profile=service.profile.profile_id, cmake_source_dir=cmake_source_dir,
                       selection=service.redactor.data(selection.to_dict()) if selection else None,
                       test_protection=protection, fault_path=preset_error.get("path") if preset_error else None)
        failure = _save_original(service, task_id, failure, current=False)
    frozen_tools = (failure.get("selection") or {}).get("tool_files")
    if not frozen_tools:
        cache = (("CMAKE_MAKE_PROGRAM", None, config.make_program),) if config.make_program else ()
        approved = selection or _freeze_tools(MissionBuildSelection("default", cache_variables=cache), config)
        frozen_tools = approved.tool_files
    return {**{k: failure[k] for k in ("phase", "command", "summary", "repairable")},
            "evidence_sha256": failure["evidence_sha256"],
            "task_id": task_id, "workspace_id": record["workspace_id"], "pre_head": before.head_commit,
            "pre_files": files, "cmake_source_dir": cmake_source_dir, "toolchain_profile": service.profile.profile_id,
            "build_config": service.redactor.data(asdict(config)), "build_config_sha256": content_sha256(asdict(config)),
            "selection": service.redactor.data(selection.to_dict()) if selection else None,
            "tool_files": [list(tool) for tool in frozen_tools], "allowed_files": scope, "test_protection": protection}


def _preserved(before, after):
    if before["test_files"] != after["test_files"]:
        raise ForgePilotError("validation_integrity", "Existing test files were removed, added or modified")
    original, candidate = Counter(map(tuple, before["registrations"])), Counter(map(tuple, after["registrations"]))
    if original - candidate:
        raise ForgePilotError("validation_integrity", "A protected CMake registration or control was removed or changed")
    if any(command in _CMAKE_FLOW for _, command, _ in candidate - original):
        raise ForgePilotError("validation_integrity", "New CMake control flow could bypass existing tests")
    if Counter(map(tuple, after["suppressions"])) - Counter(map(tuple, before["suppressions"])):
        raise ForgePilotError("validation_integrity", "The repair introduced a test or compiler suppression")


async def verify_repair(service, task_id, config, evidence, *, is_cancelled=lambda: False):
    """Verify the approved candidate in a fresh build directory on every invocation."""
    record, root, _ = service._paths(task_id)
    current = service._workspace_check(task_id)
    if (evidence["task_id"] != task_id or evidence["workspace_id"] != record["workspace_id"]
            or evidence["build_config_sha256"] != content_sha256(asdict(config)) or not evidence["repairable"]):
        raise ForgePilotError("approval_stale", "Repair source, toolchain or failure evidence differs from approval")
    before = evidence["pre_files"]
    after = current.file_hashes
    changes = [{"path": path, "before_sha256": before.get(path), "after_sha256": after.get(path)}
               for path in sorted(set(before) | set(after)) if before.get(path) != after.get(path)]
    if not changes or any(row["path"] not in evidence["allowed_files"] for row in changes):
        raise ForgePilotError("workspace_scope", "Configuration repair diff is empty or outside the approved files")
    directory = evidence["cmake_source_dir"]
    report = {"status": "failed", "summary": "", "selection": None, "changed_files": changes, "commands": [],
              "tests": {"names": [], "passed": 0, "failed": 0, "skipped": 0}, "head_commit": current.head_commit}
    protected = evidence["test_protection"]
    temporary = ExitStack()
    try:
        _preserved(protected, _test_protection(root, directory))
        selection = _resolve(service, config, directory, root)
        if tuple(map(tuple, evidence["tool_files"])) != selection.tool_files:
            raise ForgePilotError("build_selection_changed", "The repair selected different host build executables")
        report["selection"] = service.redactor.data(selection.to_dict())
        build = temporary.enter_context(_fresh_build(service))
        junit = build / "ctest.xml"
        values = service._values(root, build, report_path=junit)
        for phase in ("cmake_configure", "cmake_build", "ctest_inventory", "run_tests"):
            command = service._command(phase, values, selection=selection)
            result = await service._run(command, is_cancelled)
            audit = _record_command(service, task_id, phase, command, result)
            report["commands"].append(audit)
            if result.status == "cancelled":
                raise asyncio.CancelledError()
            if result.status != "succeeded":
                report["summary"] = audit["output_summary"]
                return report
            if phase == "ctest_inventory":
                names = BuildPipeline._inventory_names(result.stdout)
                if not names:
                    raise ForgePilotError("validation_integrity", "No tests were registered after configuration repair")
                required = set(protected["static_names"]) | set(protected["trusted_names"])
                if required - set(names):
                    raise ForgePilotError("validation_integrity", "A test covered by pre-repair evidence is missing")
                if (protected["dynamic"] or set(names) - set(protected["static_names"])) and not protected["trusted_names"]:
                    raise ForgePilotError("validation_integrity", "Dynamic tests require a trusted pre-repair inventory")
                report["tests"]["names"] = names
        try:
            executed, passed, failed, skipped = service._tests(junit)
        except _Failure as exc:
            raise ForgePilotError("validation_infrastructure", exc.summary) from None
        report["tests"].update(passed=passed, failed=failed, skipped=skipped)
        if set(executed) != set(names) or failed or skipped or not passed:
            raise ForgePilotError("validation_integrity", "CTest did not execute and pass every protected test")
        report.update(status="passed", summary="Configure, build, test inventory and CTest passed")
    except ForgePilotError as exc:
        report["summary"] = service.redactor.text(str(exc))[:8192]
    finally:
        temporary.close()
        if current != service._workspace_check(task_id):
            raise ForgePilotError("workspace_changed", "Workspace changed during configuration repair verification")
    return report
