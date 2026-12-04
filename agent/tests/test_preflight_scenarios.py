"""Exercise the release driver without any external endpoint or paid credential."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import preflight_scenarios as driver
import live_chat_acceptance
from acceptance_budget import RequestBudget
from closed_loop_support import make_loop_case, patch, done
from conftest import reply
from fixtures.mcp_http_peer import HttpPeer
from forgepilot.errors import ForgePilotError
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration, ModelProfile, ModelRoute
from live_chat_acceptance import run_chat
from live_mission_functional import run_mission
from test_mission_api_workflow import AnalysisProvider


def output_dir(tmp_path, scenario):
    parent = os.environ.get("FORGEPILOT_PREFLIGHT_EVIDENCE")
    output = Path(parent) / f"{scenario}-{uuid4().hex[:8]}" if parent else tmp_path / scenario
    output.mkdir(parents=True)
    return output


def setup_campaign(tmp_path, model_tokens=2048, mcp_requests=1):
    model_config = tmp_path / "model.json"
    config = ModelConfiguration.for_mission_roles(base_url="https://ark.cn-beijing.volces.com/api/v3",
        models={"task": "deepseek-v4-1-test-task", "chat": "deepseek-v4-1-test-chat"}, review_model="doubao-seed-2-1-test-review",
        task_family="task", review_family="independent", timeout=3)
    model_config.write_text(config.model_dump_json(), encoding="utf-8")
    args = SimpleNamespace(campaign=tmp_path / "campaign", model_config=model_config, model_tokens=model_tokens,
        max_output_tokens=512, mcp_requests=mcp_requests, proxy=None, mcp_tool="tavily-search",
        launcher_config=tmp_path / "no-saved-config", mcp_server_id=None)
    driver.prepare(args)
    return args


@pytest.mark.asyncio
async def test_legacy_paid_limits_hash_and_wire_ledger(tmp_path, monkeypatch):
    import run_product_acceptance as acceptance

    args = setup_campaign(tmp_path, model_tokens=100_000)
    data = json.loads(args.model_config.read_bytes())
    for profile, fields in zip(data["profiles"], ({}, {"max_output_tokens": None}, {"max_output_tokens": 4096}), strict=True):
        profile.pop("max_output_tokens", None)
        profile.update(fields)
    args.model_config.write_text(json.dumps(data), encoding="utf-8")
    args.max_output_tokens = 16000
    args.campaign = tmp_path / "legacy-campaign"
    driver.prepare(args)
    manifest = json.loads((args.campaign / "campaign.json").read_bytes())
    assert manifest["model_config_sha256"] == sha256(args.model_config.read_bytes()).hexdigest()

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    launcher_id = sha256(str(acceptance.ROOT).lower().encode()).hexdigest()[:16].upper()
    launcher = tmp_path / "ForgePilot/launcher" / launcher_id / "config.json"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(json.dumps({"server_args": ["--model-config", str(args.model_config)]}))
    _, settings = acceptance.saved_configuration()
    assert settings.output_limits == {"desktop-task": 12000, "desktop-chat": None, "desktop-review": 4096}
    assert settings.configuration_sha256() == "4cb9d025484d41041fffdc80017168036d8b8b6075147a7c56836580ca155946"

    sent = []
    def reply(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "OK"},
                                                      "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6}})

    monkeypatch.setenv("FORGEPILOT_API_KEY", "fake-key")
    ledger_path = args.campaign / "usage.sqlite"
    for index, route in enumerate(("task", "chat", "review")):
        ledger = RequestBudget(ledger_path, args.model_tokens, reopen=True)
        try:
            async with driver.make_gateway(manifest, ledger, route, wire_factory=lambda **_: httpx.MockTransport(reply)) as gateway:
                await gateway.for_route(route).chat([{"role": "user", "content": "OK?"}])
            parameter = "max_completion_tokens" if route == "review" else "max_tokens"
            expected = [12000, 16000, 4096][index]
            assert sent[-1][parameter] == expected
            attempt, = ledger.wire_attempts(route)
            assert (attempt["output_parameter"], attempt["output_limit"]) == (parameter, expected)
            assert ledger.snapshot()["charged_or_reserved"] == 6 * (index + 1)
        finally:
            ledger.close()


def test_paid_reader_recovers_frozen_launcher_and_rejects_drift(tmp_path, monkeypatch):
    import run_product_acceptance as acceptance

    args = setup_campaign(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(acceptance, "ROOT", tmp_path)
    path = acceptance.default_config_path(tmp_path)
    path.parent.mkdir(parents=True)
    original = json.dumps({"server_args": ["--model-config", "unused.json", "--model-config=model.json"]}).encode()
    path.write_bytes(original)
    (path.parent / "api-key.dpapi").write_bytes(b"fixture ciphertext")
    _, settings = acceptance.saved_configuration()
    revision = acceptance.configuration_revision(path)
    identity = {"model_configuration_sha256": settings.configuration_sha256(), "launcher_revision": revision}
    assert acceptance.saved_configuration(identity) == (path, settings)

    archive = path.parent / ("frozen-" + revision) / path.relative_to(tmp_path / "local")
    archive.parent.mkdir(parents=True)
    archive.write_bytes(original)
    cipher = archive.parent / "api-key.dpapi"
    cipher.write_bytes(b"fixture ciphertext")
    path.write_text(json.dumps({"server_args": ["--model-config", "daily.json"]}))
    (path.parent / "api-key.dpapi").write_bytes(b"new ciphertext")
    assert acceptance.saved_configuration(identity) == (archive, settings)
    cipher.write_bytes(b"changed ciphertext")
    with pytest.raises(ValueError, match="credential identity"):
        acceptance.saved_configuration(identity)
    cipher.write_bytes(b"fixture ciphertext")
    raw = json.loads(args.model_config.read_bytes())
    raw["profiles"][0]["max_output_tokens"] = 1024
    args.model_config.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="model configuration"):
        acceptance.saved_configuration(identity)
    archive.unlink()
    with pytest.raises(ValueError, match="Missing"):
        acceptance.saved_configuration(identity)


@pytest.mark.asyncio
async def test_reopen_charges_probe_network_error_and_pending_model(tmp_path):
    args = setup_campaign(tmp_path)
    raw_request = httpx.Request("POST", driver.TAVILY_ENDPOINT, json={"method": "tools/list"})
    def disconnected(request):
        raise httpx.ConnectError("fixture")
    for attempt in ("probe", "retry-after-restart"):
        budget = RequestBudget(args.campaign / "usage.sqlite", 2048, reopen=True)
        try:
            transport = driver.McpBudgetTransport(budget, 1, attempt, httpx.MockTransport(disconnected))
            if attempt == "probe":
                budget.reserve(1500, attempt)
                with pytest.raises(httpx.ConnectError):
                    await transport.handle_async_request(raw_request)
            else:
                with pytest.raises(ForgePilotError, match="allowance"):
                    await transport.handle_async_request(raw_request)
                with pytest.raises(ForgePilotError, match="allowance"):
                    budget.reserve(549, "fallback-model")
                assert budget.snapshot()["charged_or_reserved"] == 1500
            await transport.aclose()
        finally:
            budget.close()
    with pytest.raises(ValueError, match="ledger"):
        RequestBudget(tmp_path / "missing", 2048, reopen=True)


@pytest.mark.asyncio
async def test_restart_keeps_unverified_stop_and_mcp_allowance(tmp_path, monkeypatch):
    args = setup_campaign(tmp_path)
    monkeypatch.setenv("FORGEPILOT_API_KEY", "local-fake-credential")
    async def simulate(gateway, output, stage, *, transport_factory, **kwargs):
        stage("probe_mcp_catalog")
        transport = transport_factory()
        await transport.inner.aclose()
        def disconnected(_):
            raise httpx.ConnectError("synthetic disconnection")
        transport.inner = httpx.MockTransport(disconnected)
        try:
            await transport.handle_async_request(httpx.Request("POST", driver.TAVILY_ENDPOINT))
        finally:
            await transport.aclose()
    monkeypatch.setattr(live_chat_acceptance, "run_chat", simulate)
    for _ in range(2):
        assert await driver.run(SimpleNamespace(campaign=args.campaign, scenario="chat", resume_bug=None)) == 2
    rows = [json.loads(p.read_bytes()) for p in args.campaign.glob("chat/*/result.json")]
    assert {r["reason"] for r in rows} == {"mcp_budget", "mcp_network"}
    assert all(r["status"] == "not_verified" and r["stage"] == "probe_mcp_catalog" and r["mcp_requests_used"] == 1 for r in rows)


def test_unverified_output_model_rejected_during_offline_preparation(tmp_path):
    args = setup_campaign(tmp_path)
    args.campaign = tmp_path / "unsupported"
    args.model_config.write_text(args.model_config.read_text().replace("deepseek-v4-1-", "unknown-"))
    with pytest.raises(ValueError, match="Unverified acceptance model"):
        driver.prepare(args)
    assert not args.campaign.exists()


@pytest.mark.parametrize("endpoint", ["http://ark.cn-beijing.volces.com/api/v3", "https://ark.cn-beijing.volces.com:8765/api/v3"])
def test_unverified_provider_origin_rejected_before_initialization(tmp_path, endpoint):
    args = setup_campaign(tmp_path)
    args.campaign = tmp_path / "unsupported"
    args.model_config.write_text(args.model_config.read_text().replace("https://ark.cn-beijing.volces.com/api/v3", endpoint))
    with pytest.raises(ValueError, match="No verified total-output contract"):
        driver.prepare(args)
    assert not args.campaign.exists()


def test_citation_matches_whole_source_url():
    source = "https://example.test/ctest"
    assert live_chat_acceptance.cites_source(f"See [documentation]({source}).", [source])
    assert not live_chat_acceptance.cites_source(source + "-unrelated", [source])


def test_saved_key_is_bound_to_its_endpoint_before_decryption(tmp_path, monkeypatch):
    args = setup_campaign(tmp_path)
    manifest = json.loads((args.campaign / "campaign.json").read_bytes())
    Path(manifest["launcher_config"]).touch()
    monkeypatch.delenv("FORGEPILOT_API_KEY", raising=False)
    monkeypatch.setattr(driver, "read_config", lambda _: {"base_url": "https://different.invalid/v1"})
    monkeypatch.setattr(driver, "read_configured_key", lambda *_: pytest.fail("wrong credential read"))
    with pytest.raises(ValueError, match="different model endpoint"):
        driver.make_gateway(manifest, None, "no-wire")


@pytest.mark.asyncio
async def test_chat_same_request_citation_from_loopback_mcp(tmp_path, monkeypatch):
    output = output_dir(tmp_path, "chat")
    peer = await HttpPeer(auth="bearer").start()
    monkeypatch.setenv("FORGEPILOT_ACCEPTANCE_MCP_KEY", peer.expected_secret)
    source = "https://example.test/documentation"
    for tool, name in zip(peer.tools, ("tavily-search", "tavily-extract")):
        tool["name"] = name
        tool.pop("outputSchema")
    peer.call_result = {"content": [{"type": "text", "text": json.dumps({"results": [
        {"title": "CTest", "url": source, "content": "It generates JUnit XML."}]})}]}

    class LocalOnly(httpx.AsyncHTTPTransport):
        async def handle_async_request(self, request):
            assert request.url == httpx.URL(driver.TAVILY_ENDPOINT)
            request.url = httpx.URL(peer.endpoint)
            return await super().handle_async_request(request)

    def stream(request):
        payload = json.loads(request.content)
        assert payload["stream"] and payload["stream_options"]["include_usage"] and payload["max_tokens"] == 512
        if payload["messages"][-1]["role"] == "tool":
            delta, finish = {"content": "It generates JUnit XML. " + source}, "stop"
        else:
            name = payload["tools"][0]["function"]["name"]
            delta, finish = {"tool_calls": [{"index": 0, "id": "search1", "type": "function",
                "function": {"name": name, "arguments": '{"query":"CTest --output-junit"}'}}]}, "tool_calls"
        records = [{"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]},
                   {"choices": [], "usage": {"prompt_tokens": 200, "completion_tokens": 44, "total_tokens": 244}}]
        data = "".join("data: " + json.dumps(r) + "\n\n" for r in records) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=data)

    monkeypatch.setenv("FORGEPILOT_API_KEY", "synthetic-offline-key")
    args = setup_campaign(tmp_path, model_tokens=200_000, mcp_requests=100)
    manifest = json.loads((args.campaign / "campaign.json").read_bytes())
    budget = RequestBudget(args.campaign / "usage.sqlite", 200_000, reopen=True)
    gateway = driver.make_gateway(manifest, budget, "chat", wire_factory=lambda **kwargs: httpx.MockTransport(stream))
    try:
        stages = []
        result = await run_chat(gateway, output, stages.append, tool="tavily-search",
            transport_factory=lambda: driver.McpBudgetTransport(budget, 100, "chat", LocalOnly(trust_env=False)))
        assert result["status"] == "passed", result
        assert result["answer_cites_returned_url"] and result["successful_source_count"] == 1
        assert budget.db.execute("SELECT count(*) FROM mcp_attempts").fetchone()[0] == len(peer.records)
        assert budget.snapshot()["charged_or_reserved"] == 488
        (output / "model-wire.json").write_text(json.dumps(budget.wire_attempts("chat"), indent=2), encoding="utf-8")
    finally:
        budget.close()
        await peer.close()


@pytest.mark.asyncio
async def test_live_bug_driver_with_synthetic_model(tmp_path, git_exe):
    case = await make_loop_case(tmp_path, git_exe)
    output = output_dir(tmp_path, "bug")
    baseline = {}
    class Analyst(AnalysisProvider):
        async def chat(self, messages, tools=None):
            response = await super().chat(messages, tools)
            data = json.loads(response.message.content)
            for item in data.get("items", []):
                item["file_hash"] = sha256(baseline["source"]).hexdigest()
            return reply(json.dumps(data), usage=response.usage)

    providers = {**case.providers, "analysis": Analyst(case)}
    base = case.gateway.configuration
    config = ModelConfiguration(profiles=(*base.profiles, ModelProfile(profile_id="analysis",
        base_url="http://127.0.0.1:1/v1", api_key_ref="env:FORGEPILOT_API_KEY",
        model="fixture", family="writer")), routes=(*base.routes,
        ModelRoute(route_id="analysis", primary="analysis"), ModelRoute(route_id="orchestration", primary="analysis")))
    gateway = ModelGateway(config, secret_resolver=lambda _: "only-this-acceptance-secret",
                           provider_factory=lambda p, _: providers[p.profile_id])

    def stage(name):
        if name == "mission_analysis":
            current = json.loads((output / "mission-result.json").read_bytes())
            baseline["source"] = (Path(current["source_repository"]) / "src/value.cpp").read_bytes()
            before = baseline["source"].decode()
            providers["implement"].responses = [patch(before, before.replace("return input;", "return input < 0 ? 0 : input;")), done()]
        if name == "await_exact_plan_approval":
            review = json.loads((output / "review-package.json").read_bytes())
            (output / "human-approval.json").write_text(json.dumps(review["approval_fields"]), encoding="utf-8")
    try:
        result = await asyncio.wait_for(run_mission(gateway, output, stage=stage), timeout=240)
        assert result["status"] == "passed", result
        assert result["public_tests_passed"] and result["hidden_oracle"] == "passed" and result["patch_exported"]
    finally:
        await case.close()
