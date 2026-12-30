"""Exercise structured Agent requests through the actual HTTP payload builder."""
import json
import unittest

import httpx

from forgepilot.agents.contracts import output_schema
from forgepilot.agents.registry import AgentRegistry
from forgepilot.errors import ForgePilotError
from forgepilot.models.contracts import ToolSpec
from forgepilot.models.gateway import ModelGateway
from forgepilot.models.profiles import ModelConfiguration
from forgepilot.tools.repository_tools import ReadArguments
from test_delivery_workflow import evidence, proposal, tool_call


class AgentGatewayTests(unittest.IsolatedAsyncioTestCase):
    def client(self, agent_id, *responses):
        self.requests = []
        replies = iter(responses)

        def handle(request):
            self.requests.append(json.loads(request.content))
            response = next(replies)
            if isinstance(response, Exception):
                raise response
            message = {"role": "assistant"}
            if isinstance(response, list):
                message["tool_calls"] = response
            else:
                message["content"] = response if isinstance(response, str) else json.dumps(response)
            return httpx.Response(200, json={"choices": [{"message": message,
                "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]})

        config = ModelConfiguration.for_mission_roles(base_url="http://127.0.0.1:1/v1",
            models={"task": "writer", "chat": "chat"}, review_model="reviewer", task_family="writer",
            review_family="reviewer", timeout=30)
        self.gateway = ModelGateway(config, secret_resolver=lambda _: "offline-only",
                                    transport_factory=lambda _: httpx.MockTransport(handle))
        self.addAsyncCleanup(self.gateway.aclose)
        return (self.gateway.for_agent(AgentRegistry().get(agent_id)) if agent_id
                else self.gateway.for_route("chat"))

    async def test_plain_chat_preserves_markdown_and_messages(self):
        content = "```json\n{}\n```"
        client = self.client(None, content)
        messages = [{"role": "user", "content": "Show an example."}]
        reply = await client.chat(messages)
        self.assertEqual(reply.message.content, content)
        self.assertEqual(self.requests[0]["messages"], messages)

    async def test_plan_repair_identifies_failed_field_and_sends_schema_once(self):
        invalid = proposal()
        del invalid["task_spec"]["title"]
        client = self.client("orchestrator.v2", invalid, proposal())
        schema = output_schema("plan_task", requested_task_type="bug_fix")
        reply = await client.chat([], [], output_schema=schema)
        self.assertEqual(json.loads(reply.message.content), proposal())
        self.assertEqual([r.attempt for r in self.gateway.accounting.snapshot()], ["primary", "schema_repair"])
        first, corrected = self.requests
        prompt = first["messages"][-1]["content"]
        wire_schema = json.loads(prompt[prompt.index("{"):])
        self.assertNotIn("$id", wire_schema)
        self.assertNotIn("title", wire_schema)
        self.assertIn("title", schema)
        spec = wire_schema["$defs"]["AnalysisTaskSpec"]
        self.assertIn("title", spec["required"])
        self.assertEqual(spec["properties"]["title"]["type"], "string")
        self.assertEqual(corrected["messages"][:-2], first["messages"])
        self.assertEqual(corrected["messages"][-2], {"role": "assistant", "content": json.dumps(invalid)})
        correction = corrected["messages"][-1]["content"]
        self.assertIn("$.task_spec", correction)
        self.assertIn("title", correction)
        self.assertNotIn("$defs", correction)

    async def test_json_fence_needs_no_repair_and_counts_original_response(self):
        content = "```json\r\n" + json.dumps(evidence()) + "\r\n```"
        client = self.client("task-analyst.v1", content)
        reply = await client.chat([], output_schema=output_schema("analyze_task"))
        self.assertEqual(json.loads(reply.message.content), evidence())
        self.assertEqual(client.budget.model_calls, 1)
        self.assertEqual(client.budget.output_tokens, len(content.encode()))

    async def test_bad_fenced_content_and_extra_text_still_fail_after_one_correction(self):
        valid = json.dumps(evidence())
        for content in ('```json\n{"items":[]}\n```', '```json\n{"summary":"duplicate",' + valid[1:] + '\n```',
                        "Answer:\n```json\n" + valid + "\n```"):
            with self.subTest(content=content):
                client = self.client("task-analyst.v1", content, content)
                with self.assertRaisesRegex(ForgePilotError, "llm_schema"):
                    await client.chat([], output_schema=output_schema("analyze_task"))
                self.assertEqual(client.budget.model_calls, 2)
                self.assertEqual([r.status for r in self.gateway.accounting.snapshot()], ["schema", "schema"])

    async def test_tool_correction_and_network_retry_preserve_call_protocol(self):
        name = "repository_read_range"
        spec = ToolSpec(name=name, description="Read file", input_schema=ReadArguments.model_json_schema())
        invalid = tool_call(name, path="main.cpp", start_line=0)
        valid = tool_call(name, path="main.cpp", start_line=1)
        client = self.client("task-analyst.v1", httpx.ConnectError("offline"), [invalid], [valid])
        reply = await client.chat([], [spec], output_schema=output_schema("analyze_task"))
        self.assertEqual(reply.message.tool_calls[0].id, valid["id"])
        self.assertEqual([r.attempt for r in self.gateway.accounting.snapshot()], ["primary", "retry", "schema_repair"])
        first, retry, corrected = self.requests
        self.assertEqual(first, retry)
        self.assertEqual(first["tools"], corrected["tools"])
        read = first["tools"][0]["function"]["parameters"]
        self.assertEqual(read["properties"]["start_line"]["minimum"], 1)
        self.assertNotIn("title", read)
        self.assertIn("title", spec.input_schema)
        self.assertFalse(any("tool_calls" in message for message in corrected["messages"]))
        self.assertIn(invalid["id"], corrected["messages"][-1]["content"])
        self.assertNotIn("$defs", corrected["messages"][-1]["content"])
