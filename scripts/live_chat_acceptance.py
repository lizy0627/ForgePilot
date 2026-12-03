"""Configure a fresh Tavily preset through HTTP, then ask one synthetic question."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import sqlite3
from uuid import uuid4

import httpx

from forgepilot.conversations import ChatService
from forgepilot.api import create_app
from forgepilot.desktop_configuration import read_config
from forgepilot.mcp_tools.config import TAVILY_ENDPOINT
from forgepilot.mcp_tools.http import MCPHttpClient
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.windows_secrets import unprotect_secrets
from live_mission_functional import _save


def cites_source(answer, sources):
    urls = re.findall(r"""https?://[^\s<>"'\[\]（）。，；、]+""", answer)
    return any(url in sources or url.rstrip(").,;") in sources for url in urls)


def mcp_key(launcher, server_id, tool):
    explicit = os.environ.get("FORGEPILOT_ACCEPTANCE_MCP_KEY")
    if explicit and server_id is None:
        return explicit
    from forgepilot.server import parser
    settings = parser().parse_args(read_config(launcher)["server_args"])
    database = Path(settings.database).resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""SELECT connection_json,policy_json,secrets_dpapi FROM mcp_servers
            WHERE enabled=1 AND transport='streamable_http' AND (? IS NULL OR server_id=?)""",
                          (server_id, server_id))
        matches = []
        for connection_json, policy_json, secret in rows:
            connection, policy = json.loads(connection_json), json.loads(policy_json)
            if (connection.get("preset_id") == "tavily" and connection["endpoint"] == TAVILY_ENDPOINT
                    and connection["auth_type"] == "bearer" and tool in policy["selected_tools"] and "chat" in policy["modes"]):
                matches.append(secret)
    if len(matches) != 1:
        raise ValueError("Select one enabled saved Tavily search configuration")
    return unprotect_secrets(matches[0])["api_key"]


async def run_chat(gateway, output, stage, *, tool, transport_factory, launcher=None, server_id=None):
    # Same loopback FastAPI/SQLite server used by the Qt MCP integration.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client/tests"))
    from run_mission_tools_integration import serve_app

    stage("load_mcp_credential")
    key = mcp_key(launcher, server_id, tool)

    def connection(config):
        if config.endpoint != TAVILY_ENDPOINT:
            raise ValueError("Unexpected MCP endpoint")
        return MCPHttpClient(config, transport=transport_factory())

    candidate = {"name": "Release acceptance search", "transport": "streamable_http",
                 "connection": {"endpoint": TAVILY_ENDPOINT, "auth_type": "bearer", "preset_id": "tavily"},
                 "selected_tools": [tool], "secret_updates": {"api_key": key}}
    with tempfile.TemporaryDirectory(prefix="fp-chat-") as folder:
        with closing(SqliteEventStore(Path(folder) / "chat.sqlite", redactor=gateway.redactor)) as store:
            app = create_app(lambda _: None, store=store, chat_factory=lambda: ChatService(gateway.for_route("chat")),
                             model_client_closer=gateway.aclose)
            app.state.task_host.mcp_service.connection_factory = connection
            with serve_app(app) as url:
                return await ask(url, candidate, tool, output, stage)


async def ask(url, candidate, tool, output, stage):
    async with httpx.AsyncClient(base_url=url, trust_env=False, timeout=60) as client:
        stage("probe_mcp_catalog")
        probe = (await client.post("/api/v1/mcp/probe", json=candidate)).raise_for_status().json()
        sid = str(uuid4())
        stage("save_mcp_selection")
        (await client.put("/api/v1/mcp/servers/" + sid, json={**candidate, "base_revision": 0,
            "catalog_hash": probe["catalog_hash"]})).raise_for_status()
        stage("submit_web_question")
        cid = (await client.post("/api/v1/conversations", json={})).raise_for_status().json()["conversation_id"]
        rid = str(uuid4())
        conversation = f"/api/v1/conversations/{cid}"
        path = f"{conversation}/requests/{rid}"
        (await client.post(conversation + "/requests", json={"request_id": rid,
            "mode": "chat", "tool_mode": "web", "use_rag": False,
            "prompt": "Search for CMake CTest --output-junit documentation. Explain in one sentence and cite a URL returned by the search."})).raise_for_status()
        stage("wait_for_answer_and_tool_record")
        async with asyncio.timeout(300):
            while True:
                state = (await client.get(path)).raise_for_status().json()
                if state["status"] != "running":
                    break
                await asyncio.sleep(.25)
        detail = (await client.get(conversation)).raise_for_status().json()
        calls = (await client.get(path + "/mcp-tools")).raise_for_status().json()
        answers = [row["content"] for row in detail["messages"]
                   if row["request_id"] == rid and row["role"] == "assistant"]
        sources = [source["url"] for row in calls["items"]
                   if row["server_id"] == sid and row["tool_name"] == tool and row["status"] == "succeeded"
                   for source in row["sources"]]
        cited = len(answers) == 1 and cites_source(answers[0], sources)
        passed = (state["status"] == "completed" and state["error"] is None
                  and (calls["conversation_id"], calls["request_id"]) == (cid, rid) and cited)
        result = {"status": "passed" if passed else "failed", "conversation_id": cid, "request_id": rid,
                  "server_id": sid, "tool": tool, "request_status": state["status"], "error_code": state["error"],
                  "successful_source_count": len(sources), "answer_cites_returned_url": cited}
        _save(output / "chat-result.json", result)
        return result
