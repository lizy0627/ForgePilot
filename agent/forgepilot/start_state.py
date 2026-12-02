"""Read-only project start inspection and confirmed, index-independent Git initialization."""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

from .agents.project_context import is_starter_path
from .errors import ForgePilotError
from .git import SafeGit, _git_prefix, _run_sync
from .path_identity import path_key, path_within
from .policy import Capability
from .repository import Repository, excluded, is_link
from .workspace_manager import AUTHOR, EMAIL, repository_id_for
from .workspace_safety import (
    MAX_ENTRIES, MAX_FILES, MAX_TOTAL_BYTES, Guard, WriterLease, _identity, _open_nofollow, validate_relative,
)


def _changed():
    return ForgePilotError("baseline_changed", "Project directory, Git branch or staging area changed; preview and confirm again")


@dataclass(frozen=True)
class StartState:
    target_path: str
    kind: str
    original_branch: str | None
    operations: tuple[str, ...]
    head: str
    file_hashes: dict[str, str]
    tracked_files: tuple[str, ...]
    root_identity: tuple
    git_identity: tuple | None
    index_hash: str | None
    directory_digest: str

    def public(self):
        return {"target_path": self.target_path, "kind": self.kind, "original_branch": self.original_branch,
                "operations": list(self.operations), "preserved_files": sorted(self.file_hashes)}


_IGNORED_ARGS = ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"]


def _ignored_names(result):
    return {path.decode("utf-8").rstrip("/") for path in result.stdout.split(b"\0") if path}


def _plain_ignored_paths(workspace, guard):
    # A plain directory can already have nested .gitignore files. Ask Git to
    # apply its own patterns using private metadata outside the selected root.
    with os.scandir(guard.root) as entries:
        if not any(item.name.casefold() == ".gitignore" or item.is_dir(follow_symlinks=False) for item in entries):
            return set()
    with tempfile.TemporaryDirectory(dir=workspace.root) as temp:
        stage = Path(temp)
        if _run_sync([workspace.git_executable, "init", "--bare", "--template=", str(stage)], stage).returncode:
            raise ForgePilotError("git_failed", "Cannot inspect project ignore rules")
        result = _run_sync(_git_prefix(workspace.git_executable, guard.root, stage) + _IGNORED_ARGS, guard.root)
        if result.returncode or result.truncated:
            raise ForgePilotError("git_failed", "Cannot inspect project ignore rules")
        return _ignored_names(result)


def _contents(guard, ignored):
    """Identify the working files without opening secret or otherwise excluded paths."""
    hashes, signature = {}, []
    entries = total_bytes = 0
    repo = Repository(guard.root, "")
    pending = ["."]
    while pending:
        directory = pending.pop()
        with guard.protect(directory) as parent:
            with os.scandir(parent) as listing:
                for item in listing:
                    if directory == "." and item.name == ".git":
                        continue
                    entries += 1
                    if entries > MAX_ENTRIES:
                        raise ForgePilotError("workspace_limit", "Project start contains too many entries")
                    path = item.name if directory == "." else directory + "/" + item.name
                    info = item.stat(follow_symlinks=False)
                    if excluded(item.name) or path in ignored:
                        signature.append((path, info.st_ino, info.st_size, info.st_mtime_ns))
                        continue
                    if is_link(info):
                        raise ForgePilotError("workspace_boundary", "Project start contains a link or reparse point")
                    if stat.S_ISDIR(info.st_mode):
                        signature.append((path, info.st_ino))
                        pending.append(path)
                    elif stat.S_ISREG(info.st_mode):
                        path = repo.normalize_plan_path(path)
                        data = guard.read(path)
                        total_bytes += len(data)
                        if len(hashes) >= MAX_FILES or total_bytes > MAX_TOTAL_BYTES:
                            raise ForgePilotError("workspace_limit", "Project start exceeds the source manifest limit")
                        hashes[path] = hashlib.sha256(data).hexdigest()
                        signature.append((path, info.st_ino, info.st_mode))
                    else:
                        raise ForgePilotError("workspace_boundary", "Project start contains a special file")
    digest = hashlib.sha256(json.dumps(sorted(signature)).encode()).hexdigest()
    return hashes, digest


def source_inventory(git: SafeGit) -> tuple[dict[str, str], str]:
    """Safe, Git-visible file hashes and a directory signature for admission comparisons."""
    with git.guard.protect():
        return _contents(git.guard, _ignored_names(git.run(_IGNORED_ARGS)))


def source_file_hashes(git: SafeGit) -> dict[str, str]:
    """Byte hashes of the safe, Git-visible source files for admission and delivery."""
    return source_inventory(git)[0]


def resolve_start_build(workspace, start, task_id, directory, config):
    """Resolve presets against the exact bytes and future worktree path of this preview."""
    from .build_process import build_environment
    from .presets import preview_mission_build

    if "/" in validate_relative(task_id):
        raise ForgePilotError("workspace_identity", "Expected a single task identifier")
    guard = Guard(start.target_path)
    with guard.protect():
        if _identity(guard.root) != start.root_identity:
            raise _changed()
        marker = guard.root / ".git"
        try:
            marker_id = _identity(marker)
        except FileNotFoundError:
            marker_id = None
        if marker_id != start.git_identity:
            raise _changed()
        common = SafeGit(guard.root, workspace.git_executable).common_dir if marker_id else marker
        destination = workspace.root / "worktrees" / repository_id_for(common) / task_id
        files = {}
        repository = Repository(guard.root, "")
        for name, digest in start.file_hashes.items():
            data = guard.read(repository.normalize_plan_path(name))
            if hashlib.sha256(data).hexdigest() != digest:
                raise _changed()
            files[name] = data
    return preview_mission_build(destination, build_environment(), config, cmake_source_dir=directory,
                                 overrides=files, virtual_tree=True)


def inspect_start(workspace, path, base_ref="HEAD"):
    """Return None to continue the regular committed-project admission path."""
    guard = Guard(path)
    root = guard.root
    if path_within(root, workspace.root) or path_within(workspace.root, root):
        raise ForgePilotError("workspace_boundary", "Data directory and source repository must be separate")
    with guard.protect():
        marker = root / ".git"
        try:
            git_identity = _identity(marker)
        except FileNotFoundError:
            git_identity = None
        head, branch, index_hash, tracked = "", None, None, ()
        git = None
        if git_identity is not None:
            git = SafeGit(root, workspace.git_executable)
            head = git.run(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], allowed=(0, 1)).stdout.decode().strip()
            if head:
                if base_ref != "HEAD":
                    return None
                names = git.run(["ls-tree", "-rz", "--name-only", head]).stdout.split(b"\0")
                tracked = tuple(name.decode("utf-8") for name in names if name)
                if any(not is_starter_path(name) for name in tracked):
                    return None
            ref = git.run(["symbolic-ref", "-q", "HEAD"], allowed=(0, 1)).stdout.decode().strip()
            if ref.startswith("refs/heads/"):
                branch = ref.removeprefix("refs/heads/")
            elif not head:
                raise ForgePilotError("workspace_head", "Git HEAD must name a local branch")
            if git.git_guard.path("index", missing=True).exists():
                index_hash = hashlib.sha256(git.git_guard.read("index")).hexdigest()
        if not head and base_ref != "HEAD":
            raise ForgePilotError("workspace_base", "Project initialization requires HEAD as the base ref")
        if git:
            hashes, digest = source_inventory(git)
        else:
            hashes, digest = _contents(guard, _plain_ignored_paths(workspace, guard))
        kind = "starter" if head else ("unborn" if git_identity else "directory")
        operations = {"directory": ("git_init", "empty_commit"), "unborn": ("empty_commit",), "starter": ()}
        return StartState(str(root), kind, branch, operations[kind], head, hashes, tracked, _identity(root),
                          git_identity, index_hash, digest)


def _new_commit(workspace, git):
    workspace.policy.require(workspace.principal, Capability.COMMIT)
    tree = git.run(["hash-object", "-w", "-t", "tree", "--stdin"]).stdout.decode().strip()
    return git.run(["commit-tree", tree, "-m", "forgepilot: initialize project"],
                   env={"GIT_AUTHOR_NAME": AUTHOR, "GIT_AUTHOR_EMAIL": EMAIL,
                        "GIT_COMMITTER_NAME": AUTHOR, "GIT_COMMITTER_EMAIL": EMAIL}).stdout.decode().strip()


def _publish_directory(source, destination):
    # Windows rename fails if the destination exists. POSIX rename can replace an
    # empty directory, so use the native no-replace variant on Linux.
    if os.name == "nt":
        os.rename(source, destination)
    else:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, "renameat2", None)
        if rename is None:
            raise ForgePilotError("workspace_boundary", "Atomic no-replace directory publication is unavailable")
        if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))


def _initialized_state(state, receipt):
    return replace(state, kind="starter", head=receipt["commit"], operations=(),
                   original_branch=state.original_branch or "main", git_identity=tuple(receipt["git_identity"]))


def confirm_start(workspace, state: StartState, token: str) -> str:
    """Validate the exact preview and publish at most one initial commit.

    Construct a new repository entirely in a private directory. Publication is
    one no-replace rename. For existing Git directories only create the unborn
    branch ref with a compare-and-swap. Persist the expected identity before
    either publication so an interrupted response can be retried.
    """
    root = Guard(state.target_path)
    common = root.root / ".git"
    repository_id = "init-" + hashlib.sha256(path_key(str(common)).encode()).hexdigest()[:24]
    receipt_key = hashlib.sha256(token.encode()).hexdigest()
    receipt_name = f"initializations/{receipt_key}.json"
    with root.protect(), WriterLease(workspace.root, repository_id, "init-" + receipt_key, recover=True):
        receipt_path = workspace.guard.path(receipt_name, missing=True)
        published = None
        if receipt_path.exists():
            published = _initialized_state(state, json.loads(workspace.guard.read(receipt_name)))
        try:
            marker = _identity(common)
        except FileNotFoundError:
            marker = None
        if _identity(root.root) != state.root_identity:
            raise _changed()
        if marker != state.git_identity and (published is None or marker != published.git_identity):
            raise _changed()
        actual = inspect_start(workspace, state.target_path)
        if actual is None:
            raise _changed()
        if actual != state:
            if actual == published:
                return actual.head
            raise _changed()
        if actual.head:
            return actual.head

        workspace.guard.mkdir("initializations")
        if state.kind == "directory":
            # Same-volume staging lets us publish a fully initialized .git in a
            # single operation, even if the configured data directory is on another drive.
            stage_parent = workspace.root if workspace.root.stat().st_dev == root.root.stat().st_dev else root.root.parent
            with tempfile.TemporaryDirectory(prefix="forgepilot-init-", dir=stage_parent) as temp:
                stage = Path(temp)
                result = _run_sync([workspace.git_executable, "-C", str(stage), "init", "--template=",
                                    "--initial-branch=main", "."], stage)
                if result.returncode:
                    raise ForgePilotError("git_failed", "Cannot initialize the project Git repository")
                git = SafeGit(stage, workspace.git_executable)
                commit = _new_commit(workspace, git)
                git.run(["update-ref", "refs/heads/main", commit, "0" * len(commit)])
                receipt = _write_receipt(workspace, receipt_name, git, commit)
                if inspect_start(workspace, state.target_path) != state:
                    raise _changed()
                try:
                    _publish_directory(stage / ".git", common)
                except FileExistsError:
                    raise _changed() from None
        else:
            git = SafeGit(root.root, workspace.git_executable)
            commit = _new_commit(workspace, git)
            # Pin the HEAD file against replacement on Windows so the selected
            # unborn branch cannot be switched while its ref is being created.
            with os.fdopen(_open_nofollow(git.git_guard.path("HEAD"), write_shared=False), "rb"):
                if inspect_start(workspace, state.target_path) != state:
                    raise _changed()
                receipt = _write_receipt(workspace, receipt_name, git, commit)
                git.run(["update-ref", "refs/heads/" + state.original_branch, commit, "0" * len(commit)])
        final = inspect_start(workspace, state.target_path)
        if final != _initialized_state(state, receipt):
            raise _changed()
        return commit


def _write_receipt(workspace, receipt_name, git, commit):
    record = {"git_identity": list(git.marker_identity), "commit": commit}
    workspace.guard.write(receipt_name, json.dumps(record).encode())
    return record
