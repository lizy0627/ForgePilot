"""Exercise both execution decisions from Main.qml against a real Mission service."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

import httpx

from run_mission_tools_integration import ROOT, WORKFLOW_TEST_BINARY, serve_app
from closed_loop_support import FIXED, make_loop_case
from forgepilot.process import executable
from test_mission_scope_expansion import HASHES, scope_app
from test_workspace_manager import git


async def scenario(root, output):
    git_exe = executable(os.environ.get("FORGEPILOT_GIT"), "git")
    case = await make_loop_case(root, git_exe)
    try:
        async with scope_app(case, root, git_exe) as app:
            decisions = []
            delivery_requests = []

            def target_head():
                return git(git_exe, case.root, "rev-parse", "refs/heads/main").decode().strip()

            original_head = target_head()

            @app.middleware("http")
            async def observe(request, call_next):
                if request.method == "POST" and request.url.path.endswith("/approvals"):
                    body = await request.json()
                    response = await call_next(request)
                    decisions.append((request.url.path.split("/")[-2], body, response.status_code))
                    return response
                if request.method == "POST" and request.url.path.endswith("/delivery"):
                    body = await request.json()
                    before = target_head()
                    response = await call_next(request)
                    delivery_requests.append(dict(mode=body["mode"], confirmed=bool(body.get("token")),
                                                  before=before, after=target_head(), status=response.status_code))
                    return response
                return await call_next(request)

            with serve_app(app) as url, httpx.Client(base_url=url + "/api/v2/missions/", trust_env=False) as client:
                kit = Path(os.environ.get("FORGEPILOT_QT_KIT", "D:/Qt/6.8.3/msvc2022_64"))
                env = dict(os.environ, QT_QPA_PLATFORM="offscreen", FORGEPILOT_PLAN_URL=url,
                           FORGEPILOT_PLAN_REPO=str(case.root), FORGEPILOT_UI_OUTPUT=str(output),
                           PATH=str(kit / "bin") + os.pathsep + os.environ["PATH"])
                subprocess.run([WORKFLOW_TEST_BINARY, "realWorkbenchPlanDecision", "-o", str(output / "qt.txt") + ",txt",
                                "-o", "-,txt"], env=env, check=True, timeout=240)
                assert [status for _, _, status in decisions] == [409, 409, 202, 202], decisions
                evidence = {}
                for decision in ("rejected", "approved"):
                    receipt = json.loads((output / (decision + ".json")).read_text(encoding="utf-8"))
                    task = receipt["task_id"]
                    accepted, = [body for tid, body, status in decisions if tid == task and status == 202]
                    assert accepted["decision"] == decision
                    assert accepted["expected_revision"] == receipt["review"]["revision"]
                    assert all(accepted[key] == receipt["review"][key] for key in HASHES)
                    with case.events.locked_connection() as db:
                        rows = db.execute("SELECT status FROM approvals WHERE task_id=?", (task,)).fetchall()
                        assert [row["status"] for row in rows] == [decision]
                    graph = client.get(task + "/graph").raise_for_status().json()
                    assert graph["status"] == receipt["status"]
                    attempts = {node["node_id"]: node["attempt"] for node in graph["nodes"]}
                    artifacts = client.get(task + "/artifacts").raise_for_status().json()["items"]
                    types = {item["artifact_type"] for item in artifacts}
                    if decision == "rejected":
                        assert graph["status"] == "cancelled"
                        assert attempts["baseline_capture"] == attempts["implementer"] == 0
                        assert not types.intersection({"ChangeSet", "ValidationReport", "DeliveryBundle"})
                        worktree = Path(case.manager.record(task)["worktree_path"])
                        assert not git(git_exe, worktree, "status", "--porcelain")
                    else:
                        assert graph["status"] == "succeeded"
                        assert attempts["baseline_capture"] == attempts["implementer"] == 1
                        assert {"ChangeSet", "ValidationReport", "ReviewReport", "DeliveryBundle"} <= types
                        validation, = [a["content"] for a in artifacts if a["artifact_type"] == "ValidationReport"]
                        assert validation["status"] == "passed" and validation["hidden_oracle"] == "passed"
                        bundles = {item["producer_node"]: item for item in artifacts if item["artifact_type"] == "EvidenceBundle"}
                        analysts = ("root_cause_analysis", "impact_test_analysis")
                        assert {bundles[node]["artifact_id"] for node in analysts} == set(bundles["join_evidence"]["parent_artifact_ids"])
                        preview, confirm = delivery_requests
                        assert not preview["confirmed"] and confirm["confirmed"]
                        assert preview["before"] == preview["after"] == confirm["before"] == original_head
                        delivered_head = receipt["delivery"]["commit"]
                        assert confirm["mode"] == "squash" and receipt["delivery"]["target_branch"] == "main"
                        assert confirm["after"] == target_head() == delivered_head != original_head
                        assert git(git_exe, case.root, "rev-parse", "main^").decode().strip() == original_head
                        assert (case.root / "src/value.cpp").read_text(encoding="utf-8") == FIXED
                    evidence[decision] = dict(task=task, status=graph["status"], attempts=attempts,
                                              artifacts=sorted(types), approval=accepted)
                assert evidence["approved"]["task"] != evidence["rejected"]["task"]
                assert not git(git_exe, case.root, "status", "--porcelain")
                evidence["delivery_requests"] = delivery_requests
                (output / "decisions.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    finally:
        await case.gateway.aclose()


def run(output_root):
    output = output_root.resolve() / ("workbench-plan-" + uuid4().hex[:12])
    output.mkdir(parents=True)
    print(f"Workbench execution decision evidence: {output}", flush=True)
    with tempfile.TemporaryDirectory(prefix="fp-plan-") as temporary:
        root = Path(temporary) / "case"
        root.mkdir()
        asyncio.run(scenario(root, output))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=ROOT / "logs/client-integration")
    run(parser.parse_args().output_root)
