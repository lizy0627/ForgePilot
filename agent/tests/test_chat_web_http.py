"""Verify the answer a chat subscriber sees using the public HTTP API and a loopback MCP peer."""
import asyncio
import json
from uuid import uuid4

import httpx
import pytest
import test_mcp_http

from forgepilot.conversations import ChatService
from forgepilot.llm import ContentDelta, StreamFinished, ToolCallDelta
from forgepilot.mcp_tools.catalog import tool_alias
from test_conversations import conversation_frames
from test_mcp_api import saved, serving
from test_mcp_runtime import methods
from test_mcp_service import candidate


peers = test_mcp_http.peers
UNVERIFIED = "未经检索的模型草稿"
ANSWER = "查询结果显示，页面的版本号是 42。"
PAGE = "https://docs.example.test/version"


class StreamingModel:
    def __init__(self):
        self.steps = []
        self.requests = []

    async def stream_chat(self, messages, tools=None):
        self.requests.append((messages, tools))
        step = self.steps.pop(0)
        if callable(step):
            step = step(messages)
        if isinstance(step, str):
            yield ContentDelta(step)
            yield StreamFinished("stop", None)
        else:
            yield ContentDelta(UNVERIFIED)
            for index, (name, arguments, call_id) in enumerate(step):
                yield ToolCallDelta(index, call_id, name, json.dumps(arguments))
            yield StreamFinished("tool_calls", None)

    async def aclose(self):
        pass


async def conversation(client, **fields):
    response = await client.post("/api/v1/conversations", json=fields)
    response.raise_for_status()
    return response.json()["conversation_id"]


async def start(client, cid, *, prompt="请查询版本号", mode="web"):
    rid = str(uuid4())
    response = await client.post(f"/api/v1/conversations/{cid}/requests",
        json={"request_id": rid, "mode": "chat", "prompt": prompt, "tool_mode": mode})
    assert response.status_code == 202, response.text
    return rid


async def inspect_turn(client, cid, rid, *, status, error=None):
    path = f"/api/v1/conversations/{cid}/requests/{rid}"
    response = await client.get(path + "/events")
    response.raise_for_status()
    frames = conversation_frames(response.text)
    assert frames and all(frame["request_id"] == rid and frame["conversation_id"] == cid
                          for _, _, frame in frames)
    # Inspect every draft, including ones the client would subsequently discard.
    assert UNVERIFIED not in "".join(frame.get("text", "") for _, _, frame in frames)
    assert all(UNVERIFIED not in (frame.get("content") or "") for _, _, frame in frames)
    _, event, terminal = frames[-1]
    assert event == "answer_" + status
    if error:
        assert terminal["error_code"] == error
    state = (await client.get(path)).json()
    assert (state["status"], state["error"]) == (status, error)
    detail = (await client.get(f"/api/v1/conversations/{cid}")).json()
    assistant, = [row for row in detail["messages"] if row["request_id"] == rid and row["role"] == "assistant"]
    assert (assistant["content"], assistant["message_id"]) == (terminal["content"], terminal["message_id"])
    ledger = (await client.get(path + "/mcp-tools")).json()
    assert (ledger["request_id"], ledger["conversation_id"]) == (rid, cid)
    if ledger["items"]:
        last = ledger["items"][-1]
        for key in ("status", "tool_name", "error_code"):
            assert state["tool_activity"][key] == last[key]
    else:
        assert state["tool_activity"] is None
    return terminal["content"], ledger["items"], frames


@pytest.mark.asyncio
async def test_search_and_refused_correction_are_isolated_across_restart(tmp_path, peers):
    peer = await peers()
    peer.call_result = {"content": [{"type": "text", "text": "42"}],
                        "structuredContent": {"body": "42", "count": 1}}
    model = StreamingModel()
    with serving(tmp_path, chat_factory=lambda: ChatService(model)) as (url, _, _):
        async with httpx.AsyncClient(base_url=url, timeout=10) as client:
            sid = (await saved(client, peer))["server_id"]
            cid = await conversation(client)
            model.steps = [[(tool_alias(sid, "search"), {"query": "版本号"}, "search-ok")], ANSWER]
            first = await start(client, cid)
            answer, calls, frames = await inspect_turn(client, cid, first, status="completed")
            assert answer == ANSWER and len(model.requests) == 2
            assert [(r["server_id"], r["tool_call_id"], r["status"]) for r in calls] == [
                (sid, "search-ok", "succeeded")]
            assert "".join(e["text"] for _, event, e in frames if event == "answer_delta") == ANSWER
            # A previous successful call in this conversation cannot authorize this answer.
            model.steps = [UNVERIFIED, UNVERIFIED]
            second = await start(client, cid)
            reason, empty, _ = await inspect_turn(client, cid, second, status="failed", error="web_not_retrieved")
            assert "检索" in reason and "未" in reason and not empty and len(model.requests) == 4
            model.steps = ["快速回答"]
            quick = await start(client, cid, mode="fast")
            answer, empty, _ = await inspect_turn(client, cid, quick, status="completed")
            assert answer == "快速回答" and not empty and len(model.requests) == 5
            assert model.requests[-1][1] is None
    with serving(tmp_path) as (url, _, _):
        async with httpx.AsyncClient(base_url=url, timeout=10) as client:
            answer, restored, _ = await inspect_turn(client, cid, first, status="completed")
            assert answer == ANSWER and restored == calls
            failure, empty, _ = await inspect_turn(client, cid, second, status="failed", error="web_not_retrieved")
            assert failure == reason and not empty
            other = await conversation(client)
            assert (await client.get(f"/api/v1/conversations/{other}/requests/{first}/mcp-tools")).status_code == 404
    assert len(methods(peer, "tools/call")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("first_tool", ["project", "unselected_remote"])
async def test_only_authorized_remote_success_releases_the_answer(tmp_path, peers, cpp_repo, first_tool):
    peer = await peers()
    model = StreamingModel()
    with serving(tmp_path, chat_factory=lambda: ChatService(model)) as (url, _, _):
        async with httpx.AsyncClient(base_url=url, timeout=10) as client:
            sid = (await saved(client, peer))["server_id"]  # Only search is authorized.
            cid = await conversation(client, repository_path=str(cpp_repo))
            if first_tool == "project":
                call = ("repository_read_range", {"path": "main.cpp"}, "read")
            else:
                call = (tool_alias(sid, "fetch"), {"query": PAGE}, "unselected")
            model.steps = [[call], UNVERIFIED, UNVERIFIED]
            rid = await start(client, cid, mode="auto", prompt="读取当前项目并联网搜索版本号")
            reason, calls, frames = await inspect_turn(client, cid, rid, status="failed", error="web_not_retrieved")
            assert not calls and "未" in reason and "检索" in reason
            finished, = [e for _, event, e in frames if event == "tool_activity" and e["activity"] == "finished"]
            assert finished["success"] == (first_tool == "project")
            assert not methods(peer, "tools/call")


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["corrected", "project_then_search", "search_then_fetch"])
async def test_web_followup_batches_use_actual_observations(tmp_path, peers, cpp_repo, scenario):
    peer = await peers()
    peer.tools[1]["inputSchema"] = {
        "type": "object", "properties": {"url": {"type": "string"}},
        "required": ["url"], "additionalProperties": False,
    }
    peer.call_results = {
        "search": {"content": [{"type": "text", "text": PAGE}], "structuredContent": {"count": 1, "body": PAGE}},
        "fetch": {"content": [{"type": "text", "text": "42"}], "structuredContent": {"count": 1, "body": "42"}},
    }
    model = StreamingModel()
    with serving(tmp_path, chat_factory=lambda: ChatService(model)) as (url, _, _):
        async with httpx.AsyncClient(base_url=url, timeout=10) as client:
            sid = (await saved(client, peer, config=candidate(peer, selected_tools=["search", "fetch"])))["server_id"]
            cid = await conversation(client, repository_path=str(cpp_repo))
            search = [(tool_alias(sid, "search"), {"query": "version"}, "search-2")]
            read = [("repository_read_range", {"path": "main.cpp"}, "read-1")]
            def fetch(messages):
                search_result, = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                page = json.loads(search_result["output"])["structuredContent"]["body"]
                return [(tool_alias(sid, "fetch"), {"url": page}, "fetch-2")]

            if scenario == "project_then_search":
                model.steps = [read, search, ANSWER]
                rid = await start(client, cid, prompt="检查当前项目 main.cpp 并联网查询版本号", mode="auto")
            else:
                model.steps = [search, fetch, ANSWER] if scenario == "search_then_fetch" else [UNVERIFIED, search, ANSWER]
                rid = await start(client, cid, prompt="搜索版本信息并打开搜索结果页面")
            answer, calls, frames = await inspect_turn(client, cid, rid, status="completed")
            assert answer == ANSWER and len(model.requests) == 3
            if scenario == "corrected":
                assert UNVERIFIED not in json.dumps(model.requests[1][0], ensure_ascii=False)
            if scenario == "project_then_search":
                local, = [m for m in model.requests[1][0] if m["role"] == "tool"]
                assert local["tool_call_id"] == "read-1" and json.loads(local["content"])["success"]
                assert "main" in json.loads(local["content"])["output"]
            if scenario == "search_then_fetch":
                observed, = [json.loads(m["content"]) for m in model.requests[1][0] if m["role"] == "tool"]
                assert observed["success"] and PAGE in observed["output"]
                assert methods(peer, "tools/call")[1]["body"]["params"]["arguments"] == {"url": PAGE}
                extracted, = [json.loads(m["content"]) for m in model.requests[2][0]
                              if m.get("tool_call_id") == "fetch-2"]
                assert extracted["success"] and json.loads(extracted["output"])["structuredContent"]["body"] == "42"
            expected = [("search", "search-2"), ("fetch", "fetch-2")] if scenario == "search_then_fetch" else [("search", "search-2")]
            assert [(r["tool_name"], r["tool_call_id"]) for r in calls] == expected
            assert [r["body"]["params"]["name"] for r in methods(peer, "tools/call")] == [t for t, _ in expected]
            assert all(r["server_id"] == sid and r["status"] == "succeeded" for r in calls)
            assert [e["tool_call_id"] for _, event, e in frames if event == "tool_activity" and e.get("success")] == (
                (["read-1"] if scenario == "project_then_search" else []) + [i for _, i in expected])


@pytest.mark.asyncio
async def test_web_two_batches_share_eight_call_budget(tmp_path, peers):
    peer = await peers()
    model = StreamingModel()
    with serving(tmp_path, chat_factory=lambda: ChatService(model)) as (url, _, _):
        async with httpx.AsyncClient(base_url=url, timeout=15) as client:
            sid = (await saved(client, peer, config=candidate(peer, selected_tools=["search", "fetch"])))["server_id"]
            cid = await conversation(client)
            search, fetch = (tool_alias(sid, name) for name in ("search", "fetch"))
            model.steps = [
                [(search, {"query": str(i)}, f"search-{i}") for i in range(5)],
                [(fetch, {"query": str(i)}, f"fetch-{i}") for i in range(4)],
                ANSWER,
            ]
            rid = await start(client, cid, prompt="搜索并打开结果页面")
            answer, calls, _ = await inspect_turn(client, cid, rid, status="completed")
            assert answer == ANSWER and len(model.requests) == 3
            assert [r["tool_call_id"] for r in calls] == (
                [f"search-{i}" for i in range(5)] + [f"fetch-{i}" for i in range(3)])
            assert len(methods(peer, "tools/call")) == 8
            messages, specs = model.requests[-1]
            assert not specs
            ninth, = [m for m in messages if m.get("tool_call_id") == "fetch-3"]
            assert json.loads(ninth["content"])["error"].startswith("mcp_budget")


@pytest.mark.asyncio
@pytest.mark.parametrize(("scenario","status","error"), [
    ("unconfigured", "failed", "web_unavailable"),
    ("auth", "failed", "mcp_auth"),
    ("timeout", "failed", "mcp_timeout"),
    ("cancelled", "cancelled", None),
])
async def test_web_failure_reaches_subscriber_and_history(tmp_path, peers, monkeypatch, scenario, status, error):
    peer = await peers()
    model = StreamingModel()
    with serving(tmp_path, chat_factory=lambda: ChatService(model)) as (url, _, _):
        async with httpx.AsyncClient(base_url=url, timeout=10) as client:
            cid = await conversation(client)
            if scenario != "unconfigured":
                sid = (await saved(client, peer))["server_id"]
                model.steps = [[(tool_alias(sid, "search"), {"query": "version"}, "failed-search")]]
                peer.fail_on = "tools/call"
                peer.mode = "401" if scenario == "auth" else "hang"
                if scenario == "timeout":
                    monkeypatch.setattr("forgepilot.mcp_tools.manager.EXECUTION_TIMEOUT", 0.5)
            rid = await start(client, cid)
            if scenario == "cancelled":
                await asyncio.wait_for(peer.streaming.wait(), 5)
                stopped = await client.post(f"/api/v1/conversations/{cid}/requests/{rid}/stop")
                assert stopped.json()["status"] == "cancelled"
            reason, calls, _ = await inspect_turn(client, cid, rid, status=status, error=error)
            if scenario == "unconfigured":
                assert not model.requests and not calls
                assert "联网" in reason and any(word in reason for word in ("配置", "可用", "设置"))
            else:
                record, = calls
                assert (record["tool_call_id"], record["server_id"], record["status"]) == ("failed-search", sid, status)
                if error:
                    assert record["error_code"] == error
                assert len(model.requests) == 1 and len(methods(peer, "tools/call")) == 1
                if scenario == "auth":
                    assert any(word in reason for word in ("认证", "鉴权", "凭据", "授权"))
                elif scenario == "timeout":
                    assert "超时" in reason
                else:
                    assert "停止" in reason and "未" in reason and "检索" in reason
