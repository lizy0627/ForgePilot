"""Per-Mission analysis tools on loopback HTTP admission and cold recovery."""
import asyncio
import json
from pathlib import Path
from threading import Event

import httpx
import pytest

import test_mcp_http
from forgepilot.agents.analysis import AnalysisService
from forgepilot.agents.analysis_tools import build_analysis_registry
from forgepilot.mcp_tools.catalog import tool_alias
from forgepilot.orchestration import GraphRunner
from mission_tools_support import MissionToolsCase, response, tool
from test_api_network import serving_app
from test_mcp_api import PREFIX, saved
from test_mcp_service import candidate
from test_mission_tools import settled

peers = test_mcp_http.peers


def analyst_tools(analysis):
    registry = build_analysis_registry(analysis.repository, retrieval=analysis.retrieval,
        intelligence=analysis.intelligence, approved_mcp=analysis.approved_mcp,
        approved_server_ids=analysis.approved_server_ids,
        external_mcp_allowed=bool(analysis.approved_server_ids))
    return frozenset(spec.name for spec in registry.get_specs())


@pytest.mark.asyncio
async def test_first_graph_and_cold_resume_use_the_same_task_tools(tmp_path, git_exe, rg_exe, monkeypatch):
    graph = AnalysisService.graph
    first_graph = {}

    def inspect_graph(service, *args, **kwargs):
        root = service.repository.root
        if root not in first_graph:
            first_graph[root] = (service, analyst_tools(service))
        return graph(service, *args, **kwargs)

    monkeypatch.setattr(AnalysisService, "graph", inspect_graph)
    tasks = {}

    def inspect_cached(case, task_id, use_rag):
        workflow = case.app.state.mission_host._services[task_id]
        root = Path(workflow.workspace.record(task_id)["worktree_path"])
        initial, names = first_graph[root]
        analysis = workflow._analysis_for(task_id)
        legacy = GraphRunner(case.store, workflow.runner.handlers)
        storage = case.store.graph_storage
        for runner in (workflow.runner, analysis.runner):
            assert runner.store is runner.recovery.store is storage.graphs
            assert runner.checkpoints is runner.recovery.checkpoints is storage.checkpoints
            assert runner.artifacts is runner.recovery.artifacts is storage.artifacts
            assert runner.coordinator is runner.recovery.coordinator is legacy.coordinator
        assert analysis is initial
        assert workflow._analysis_for(task_id) is analysis
        assert analysis.repository.root == analysis.intelligence.repository.root == root
        assert root != case.source
        assert analyst_tools(analysis) == names
        assert "repository_get_symbol" in names
        assert ("rag_retrieve" in names) == use_rag
        assert any(name.startswith("mcp_") for name in names) == use_rag
        if use_rag:
            assert analysis.retrieval.repository.root == root
            assert analysis.approved_server_ids == (sid,)
        return names

    case = MissionToolsCase(tmp_path, git_exe=git_exe, rg_exe=rg_exe)
    try:
        sid = await case.seed_mcp()
        with serving_app(case.app) as url:
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=45) as client:
                for use_rag in (True, False):
                    created = await client.post("/api/v2/missions", json={
                        "repository_path": str(case.source), "request": "Inspect the current value function",
                        "use_rag": use_rag, "mcp_server_ids": [sid] if use_rag else []})
                    assert created.status_code == 202, created.text
                    task_id = created.json()["task_id"]
                    result = await settled(client, f"/api/v2/missions/{task_id}")
                    assert result["status"] == "awaiting_human", result
                    frozen = await client.get(f"/api/v2/missions/{task_id}/graph")
                    tasks[task_id] = (use_rag, frozen.json()["definition_hash"])
                expected = {task_id: inspect_cached(case, task_id, use_rag)
                            for task_id, (use_rag, _) in tasks.items()}
                assert len(first_graph) == 2
    finally:
        case.store.close()

    first_graph.clear()
    reopened = MissionToolsCase(tmp_path, git_exe=git_exe, rg_exe=rg_exe)
    try:
        with serving_app(reopened.app) as url:
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=45) as client:
                for task_id, (use_rag, frozen_hash) in tasks.items():
                    path = f"/api/v2/missions/{task_id}"
                    current = (await client.get(path)).json()
                    resumed = await client.post(path + "/resume", json={
                        "expected_revision": current["current_revision"]})
                    assert resumed.status_code == 202, resumed.text
                    assert resumed.json()["recovery"]["evidence"]["definition"] == frozen_hash
                    assert inspect_cached(reopened, task_id, use_rag) == expected[task_id]
                assert not reopened.provider.seen
    finally:
        reopened.store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_changed", [False, True], ids=["same-catalog", "changed-catalog"])
async def test_running_mission_reconnects_to_admitted_endpoint_and_tool(
        tmp_path, git_exe, rg_exe, peers, monkeypatch, catalog_changed):
    original = await peers(fail_on="tools/call")
    replacement = await peers()
    case = MissionToolsCase(tmp_path, git_exe=git_exe, rg_exe=rg_exe)
    first_failed, settings_saved = Event(), Event()
    try:
        with serving_app(case.app) as url:
            async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=45) as client:
                record = await saved(client, original, config=candidate(original, modes=["task"]))
                sid = record["server_id"]
                alias = tool_alias(sid, "search")
                chat = case.provider.chat

                async def analyst(messages, tools=None):
                    external = [item.name for item in tools or () if item.name.startswith("mcp_")]
                    if external:
                        assert external == [alias]
                        assert "rag_retrieve" not in {item.name for item in tools}
                    if external and "You are root-cause-analyst.v1" in messages[0]["content"]:
                        observed = [msg for msg in messages if msg["role"] == "tool"]
                        if not observed:
                            return response(calls=[tool("repository_get_symbol",
                                {"path": "src/value.cpp", "line": 1, "column": 5}, "symbol"),
                                tool(alias, {"query": "original request"}, "first")])
                        if observed[-1]["tool_call_id"] == "first":
                            assert json.loads(observed[-1]["content"])["error_code"] == "mcp_transient"
                            first_failed.set()
                            assert await asyncio.to_thread(settings_saved.wait, 45)
                            return response(calls=[tool(alias, {"query": "explicit retry"}, "second")])
                    # Only the root-cause analyst asks the external source in this scenario.
                    local_tools = [item for item in tools or () if not item.name.startswith("mcp_")]
                    return await chat(messages, local_tools)

                monkeypatch.setattr(case.provider, "chat", analyst)
                original.records.clear()
                original.mode = "500"
                created = await client.post("/api/v2/missions", json={"repository_path": str(case.source),
                    "request": "Investigate the current value function", "mcp_server_ids": [sid], "use_rag": False})
                assert created.status_code == 202, created.text
                task_id = created.json()["task_id"]
                assert await asyncio.to_thread(first_failed.wait, 45)
                try:
                    updated = await client.put(f"{PREFIX}/servers/{sid}", json={
                        **candidate(replacement, modes=["task"], selected_tools=["fetch"]),
                        "base_revision": record["revision"], "catalog_hash": record["catalog_hash"]})
                    assert updated.status_code == 200, updated.text
                    assert updated.json()["revision"] == record["revision"] + 1
                    original.mode = "normal"
                    if catalog_changed:
                        original.tools[0]["annotations"]["readOnlyHint"] = False
                finally:
                    settings_saved.set()

                result = await settled(client, f"/api/v2/missions/{task_id}")
                assert result["mcp_server_ids"] == [sid] and result["use_rag"] is False
                mcp_context = result["tool_context"]["mcp"]
                assert mcp_context["servers"] == [
                    {"server_id": sid, "name": record["name"], "tools": ["search"]}]
                assert case.store.missions.metadata(task_id)["mcp_server_revisions"] == [record["revision"]]
                requests = [row["body"] for row in original.records]
                assert sum(msg.get("method") == "initialize" for msg in requests) == 2
                expected_calls = [("search", {"query": "original request"})]
                if catalog_changed:
                    assert result["status"] == "failed", result
                    assert "mcp_catalog_changed" in mcp_context["fallback_reasons"]
                else:
                    assert result["status"] == "awaiting_human" and mcp_context["used"], result
                    expected_calls.append(("search", {"query": "explicit retry"}))
                assert [(msg["params"]["name"], msg["params"]["arguments"]) for msg in requests
                        if msg.get("method") == "tools/call"] == expected_calls
                assert all(row["body"].get("method") != "tools/call" for row in replacement.records)
    finally:
        settings_saved.set()
        case.store.close()
