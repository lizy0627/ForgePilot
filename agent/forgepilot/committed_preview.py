"""Read-only preview of an existing Git project, including an optional selected patch."""
from hashlib import sha256
from pathlib import Path

from .artifacts.canonical import content_sha256
from .build_process import build_environment
from .errors import ForgePilotError
from .git import SafeGit
from .path_identity import path_within
from .presets import preview_mission_build, validated_cmake_source_dir
from .repository import excluded
from .start_state import source_inventory
from .workspace_manager import repository_id_for, resolve_base_ref
from .workspace_safety import path_identity, validate_relative


def cmake_source_selection(file_hashes, overrides, requested):
    """Discover projects in the exact Git baseline, including selected working changes."""
    files = set(file_hashes)
    for path, data in overrides.items():
        if data is None:
            files.discard(path)
        else:
            files.add(path)
    build_trees = {Path(name).parent for name in files if name.endswith("/CMakeCache.txt")}
    candidates = set()
    for name in files:
        path = Path(name)
        if path.name != "CMakeLists.txt":
            continue
        if any(excluded(part) or part.casefold() in {"tests", "test", "fixtures", "eval", "examples",
               "samples", "_deps", "third_party", "vendor"} for part in path.parent.parts):
            continue
        if build_trees.intersection(path.parents):
            continue
        candidates.add(path.parent.as_posix())
    # Empty repositories may bootstrap a project at their root.
    choices = sorted(candidates or {"."})
    if requested is not None:
        validated_cmake_source_dir(requested)
        if requested not in choices:
            raise ForgePilotError("cmake_source_dir", "Select a CMake source directory from this repository baseline")
        return choices, requested
    if "." in choices:
        return choices, "."
    return choices, choices[0] if len(choices) == 1 else None


def _identity_and_files(git, base_ref):
    head = resolve_base_ref(git, "HEAD")
    base = head if base_ref == "HEAD" else resolve_base_ref(git, base_ref)
    branch = git.current_branch()
    index = git.git_guard
    index_sha = sha256(index.read("index")).hexdigest() if index.path("index", missing=True).exists() else None
    files, directories = source_inventory(git)
    identity = content_sha256([path_identity(git.root), path_identity(git.git_dir), path_identity(git.common_dir),
                               head, base, branch, index_sha, directories, files])
    return identity, head, base, branch, files


def committed_identity(workspace, fields):
    git = SafeGit(fields["repository_path"], workspace.git_executable)
    return _identity_and_files(git, fields["base_ref"])[0]


def inspect_committed(workspace, fields, config):
    git = SafeGit(fields["repository_path"], workspace.git_executable)
    if path_within(git.root, workspace.root) or path_within(workspace.root, git.root):
        raise ForgePilotError("workspace_boundary", "Data directory and source repository must be separate")
    base_ref = fields.get("base_ref", "HEAD")
    identity, head, base, branch, files = _identity_and_files(git, base_ref)
    committed = workspace._tree_bytes(git, base)
    selected = fields.get("baseline_paths", ())
    source = workspace.committed_source_view(git, committed, selected)
    if selected and base != head:
        raise ForgePilotError("baseline_changed", "Selected working changes require the current HEAD baseline")
    patch = workspace.selected_patch(git, head, sorted(source["files"])) if selected else b""
    choices, directory = cmake_source_selection(committed, source["files"], fields.get("cmake_source_dir"))
    selection = None
    if directory is not None:
        # Expand preset sourceDir/fileDir macros against the exact future Worktree path.
        # The virtual preset reader only uses committed bytes plus confirmed selections.
        task_id = validate_relative(fields.get("_task_id", "preview"))
        if "/" in task_id:
            raise ForgePilotError("workspace_identity", "Expected a single task identifier")
        destination = workspace.root / "worktrees" / repository_id_for(git.common_dir) / task_id
        selection = preview_mission_build(destination, build_environment(), config, overrides=committed | source["files"],
                                         cmake_source_dir=directory, virtual_tree=True)
    if _identity_and_files(git, base_ref)[0] != identity or source["source_head"] != head:
        raise ForgePilotError("baseline_changed", "Source files, branch or staging area changed; preview again")
    preserved = set(files) | {name for name, digest in source["file_hashes"].items() if digest is not None}
    return {"identity": identity, "source_head": head, "base_commit": base,
            "file_hashes": source["file_hashes"], "patch_sha256": sha256(patch).hexdigest() if selected else None,
            "baseline_paths": list(selected), "changed_files": source["changed_files"],
            "patch": patch.decode("utf-8", errors="replace"), "selection": selection,
            "cmake_source_candidates": choices, "cmake_source_dir": directory,
            "initialization": {"kind": "existing", "original_branch": branch, "target_path": str(git.root),
                               "operations": [], "preserved_files": sorted(preserved)}}
