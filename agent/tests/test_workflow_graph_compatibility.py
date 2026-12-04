"""Frozen graph hashes from bdbcd08 and complete pre-upgrade payloads from 484de11."""
import asyncio
from contextlib import ExitStack
from dataclasses import asdict, replace
from hashlib import sha256
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from forgepilot.agents.analysis import AnalysisService
from forgepilot.agents.definitions import AgentLimits
from forgepilot.agents.delivery import DeliveryWorkflow
from forgepilot.agents.implementation import ImplementationService
from forgepilot.agents.prompts import SYSTEM_PROMPTS, get_prompt
from forgepilot.artifacts.canonical import content_sha256
from forgepilot.errors import ForgePilotError
from forgepilot.mission_events import append_mission_event
from forgepilot.missions import MissionService
from forgepilot.mission_tools import MissionToolDependencies
from forgepilot.models.gateway import ModelGateway
from forgepilot.orchestration.graph import validate_graph
from forgepilot.orchestration.models import GraphDefinition, NodeStatus
from forgepilot.repository import Repository
from forgepilot.sqlite_store import SqliteEventStore
from forgepilot.task_host import TaskHost
from forgepilot.workspace_manager import WorkspaceManager
from conftest import reply
from test_analysis_tools import evidence
from test_analysis_workflow import AnalysisProvider, plan_data, request, service_for, spec_data
from test_bootstrap_analysis import repository
from test_implementation_workflow import close_case, completed, make_case, patch
from test_mission_factory import configuration
from test_workspace_manager import committed_repo


IMPLEMENTATION_ANALYSIS_V1 = "ba7d3e4455d04043bfa755ad94d3274806df02fee99df58b5735b64827505921"
DELIVERY_ANALYSIS_V2 = "5d2c814436dd98764ffc093e97ed8be5d8779d6377b906e0a67a69ee5be69665"
V1_ANALYSIS_HASHES = {
    "orchestrator.v1": "3abaeb6bbde1d17e686a9d91a58c57ff7a18367bfde8cff0c47faf4620c7e9c7",
    "root-cause-analyst.v1": "993883c07eed3ab66162fcd4638620608f27bf55642f880af9629548bbac50ee",
    "impact-test-analyst.v1": "5ce96bc51dfd45d7b6c79477db46aedbedf706c415c6689e5ef3727c095e8c41",
}

# Pin complete UTF-8 system messages, including the shared boundary and stage suffix.
# The retained v1 copy is from 51fcc9d. Earlier v1 graphs can share its Agent hash.
ORCHESTRATOR_STAGE_HASHES = {
    "orchestrator-prompt.v1": {
        "draft_task_spec": "9b6c96442c325a87ecb4a09e089fd5ec2bcdf9f6c9720725cf85e3e027e320b6",
        "generate_plan": "c9f08bdeb892c61d03e5f1d284b12f457e1585016eec93172a9a9f3720f2cfc1",
    },
    "orchestrator-prompt.v2": {
        "draft_task_spec": "60ac12b5d2fc971bdc190107bf0f7614f716eb3be68b22d5c6134b195576c20e",
        "generate_plan": "fd7810ef7886b09574033297ceeba2bfa7e05a42e1f12c97553bf80585373404",
    },
}


def test_registered_orchestrator_versions_preserve_stage_prompts():
    assert {
        version: {
            stage: sha256(get_prompt("orchestrator.v1", stage, prompt_version=version).encode("utf-8")).hexdigest()
            for stage in ("draft_task_spec", "generate_plan")
        }
        for version in SYSTEM_PROMPTS if version.startswith("orchestrator-prompt.")
    } == ORCHESTRATOR_STAGE_HASHES


def frozen_graph(name):
    # Independent JSON documents captured with the workflow builders at 484de11.
    # gzip shares the many identical node fragments across the graph-version matrix.
    path = Path(__file__).with_name("fixtures") / "workflow_graphs_484de11.json.gz"
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return GraphDefinition.from_dict(json.load(stream)[name])


@pytest.mark.asyncio
async def test_frozen_v1_analysis_executes_the_51fcc9d_prompts_and_join(tmp_path, git_exe):
    root = repository(tmp_path, git_exe, {"Counter.cpp": b"int Counter::increment() {\nreturn ++n; }\n"})
    provider = AnalysisProvider(root)
    gateway = ModelGateway(configuration(), secret_resolver=lambda _: "offline",
                           provider_factory=lambda *_: provider)
    manager = WorkspaceManager(tmp_path / "workspaces", git_executable=git_exe)
    events = SqliteEventStore(tmp_path / "frozen.sqlite3", workspace_backend=manager)
    task_id = str(uuid4())
    try:
        manager.create(root, task_id)
        validator = SimpleNamespace(workspace=manager)
        initial = DeliveryWorkflow(events, manager, gateway, validator=validator)
        graph = frozen_graph("2/multi/analysis")
        for node in graph.nodes:
            if node.agent_id in V1_ANALYSIS_HASHES:
                assert node.agent_definition_hash == V1_ANALYSIS_HASHES[node.agent_id]
        initial._create_run(task_id, graph, ())
        reopened = DeliveryWorkflow(events, manager, gateway, validator=validator)
        result = await reopened.run(task_id)
        assert result.status is NodeStatus.AWAITING_HUMAN
        assert result.definition_hash == graph.definition_hash
        # SHA-256 of the exact stage-specific system messages at 51fcc9d.
        assert {stage: sha256(messages[0]["content"].encode()).hexdigest()
                for stage, messages, _ in provider.seen} == {
            "draft": ORCHESTRATOR_STAGE_HASHES["orchestrator-prompt.v1"]["draft_task_spec"],
            "root": "9f4666612ea8025358e479806a6db89d211e3aab2e3bd924abee0356499a002e",
            "impact": "1f337d9dab20c34085692b77e2e320050a731971959993b05a49b096f4d98583",
            "plan": ORCHESTRATOR_STAGE_HASHES["orchestrator-prompt.v1"]["generate_plan"],
        }
        plan_messages = next(messages for stage, messages, _ in provider.seen if stage == "plan")
        payload = json.loads(next(m["content"] for m in plan_messages if m["role"] == "user"))
        assert payload["evidence"]["content"]["summary"] == (
            "Root Cause and Impact/Test evidence joined; original provenance retained in parent artifacts.")
        assert {call.prompt_version for call in gateway.accounting.snapshot()} == {
            "orchestrator-prompt.v1", "root-cause-analyst-prompt.v1", "impact-test-analyst-prompt.v1"}
    finally:
        await gateway.aclose()
        events.close()


@pytest.fixture
def graph_workflow_factory(tmp_path):
    sessions = ExitStack()

    def make(workflow_type, *, single_agent=False, frozen_selection=None, output_limits=None):
        events = SqliteEventStore(tmp_path / "frozen.sqlite3", artifact_root=tmp_path / "artifacts")
        sessions.callback(events.close)
        manager = WorkspaceManager(tmp_path / "workspace")
        gateway = ModelGateway(configuration(), secret_resolver=lambda _: "offline", output_limits=output_limits)
        kwargs = {"validator": SimpleNamespace(workspace=manager)} if workflow_type is DeliveryWorkflow else {}
        service = workflow_type(events, manager, gateway, single_agent=single_agent, **kwargs)
        if frozen_selection is not None:
            selection = SimpleNamespace(to_dict=lambda: frozen_selection)
            service.configure_mission_tools(MissionToolDependencies("frozen", selection, {}))
        service.repository_for = lambda _: None
        return service

    with sessions:
        yield make


def test_reopening_paid_approval_verifies_each_historical_profile_limit(graph_workflow_factory):
    limits = {"writer": 4096, "reviewer": None}
    original = graph_workflow_factory(DeliveryWorkflow, output_limits=limits)
    graph = frozen_graph("2/multi/paid")
    assert original.graph().node("execution_approval").settings == graph.node("execution_approval").settings
    legacy = configuration().model_dump(mode="json")
    for profile in legacy["profiles"]:
        profile["max_output_tokens"] = limits[profile["profile_id"]]
    assert graph.node("execution_approval").settings["model_configuration_hash"] == content_sha256(legacy)
    original.runner.store.create_run("frozen", validate_graph(graph))
    original.events.close()

    reopened = graph_workflow_factory(DeliveryWorkflow, output_limits=limits)
    assert reopened.load_frozen_graph("frozen").definition_hash == graph.definition_hash
    reopened.events.close()
    changed = graph_workflow_factory(DeliveryWorkflow, output_limits={**limits, "writer": 8192})
    with pytest.raises(ForgePilotError, match="Frozen delivery graph changed"):
        changed.load_frozen_graph("frozen")


def test_mixed_analysis_versions_cannot_resume_as_a_frozen_graph(graph_workflow_factory):
    service = graph_workflow_factory(DeliveryWorkflow)
    current = frozen_graph("2/multi/analysis-prompt-v2")
    mixed = frozen_graph("2/multi/analysis").to_dict()
    for node in mixed["nodes"]:
        if node["node_id"] == "generate_plan":
            node["agent_definition_hash"] = current.node("generate_plan").agent_definition_hash
    service.runner.store.create_run("frozen", validate_graph(GraphDefinition.from_dict(mixed)))
    service.events.close()
    reopened = graph_workflow_factory(DeliveryWorkflow)
    with pytest.raises(ForgePilotError, match="graph_definition"):
        reopened.load_frozen_graph("frozen")


@pytest.mark.parametrize("paused,action", [
    ("implementer", "resume"), ("repair_1", "resume"), ("delivery_bundle", "retry"),
])
def test_paused_single_agent_projects_actions_from_frozen_roles(graph_workflow_factory, paused, action):
    workflow = graph_workflow_factory(DeliveryWorkflow, single_agent=True)
    graph = workflow.graph()
    workflow.runner.store.create_run("frozen", validate_graph(graph))
    events = workflow.events
    with events._transaction():
        append_mission_event(events, "frozen", "task.created", {"orchestration_mode": "single_agent"})
        events._db.execute("UPDATE task_graph_runs SET status='retryable' WHERE task_id='frozen'")
        events._db.execute("UPDATE graph_node_states SET status='retryable' WHERE task_id='frozen' AND node_id=?", (paused,))

    host = MissionService(TaskHost(lambda _: None, store=events))
    projected = host.graph("frozen")
    assert {n["node_id"]: n["retry_actions"] for n in projected["nodes"] if n["retry_actions"]} == {paused: [action]}
    assert projected["definition"] == graph.to_dict()
    assert projected["definition_hash"] == graph.definition_hash
    if action == "resume":
        with pytest.raises(ForgePilotError, match="recovery_confirmation_required"):
            workflow.runner.admit_retry("frozen", graph, paused, expected_revision=projected["current_revision"])
    else:
        admitted = workflow.runner.admit_retry("frozen", graph, paused, expected_revision=projected["current_revision"])
        assert admitted.revision == projected["current_revision"] + 1


# A locked delivery graph keeps its historical .v2 ID even at graph versions 3 and 4.
@pytest.mark.parametrize("version,single_agent,mode,frozen_hash,json_sha256", [
    (1, False, "plain",
     "309bad066dae7582864abc4c5add6d5a5ae66fbb4932a026a0d5fcbb281e42d2",
     "666212b22d0566c6d0e74ca33003a6dab8a649be6d460743393b7cde7d991bb5"),
    (1, False, "analysis",
     IMPLEMENTATION_ANALYSIS_V1,
     "4c89278cff7f4054f700b6179f29e801088bdd81230844fdda34eb12a6dd735d"),
    (1, False, "locked",
     "60d4da1c1e0a9ce766f8e592f8226eb843e4feb3be29d210cbaf6df9b372368c",
     "3728e24386c6938d705baeb07cdcf989faeda3e309e5660497ad2f5bf20cca71"),
    (2, False, "plain",
     "418f6c965a6e07510360a66c1a2636c395e79710b38db1eb7c6dfa45dbc18fd4",
     "7063de44a80c65aa13db39d086b48c2cf81129f8a2f6ad6d24b2e4eaefe759ce"),
    (2, False, "analysis",
     DELIVERY_ANALYSIS_V2,
     "d88b8c5b74858baf3d670892b28c6894da1b7d75389d61e304bd6b9562697e19"),
    (2, False, "locked",
     "768758a757263cd2cba4fe753fcd60f41d6f48cb42eba8478e37f7e79b5c8a10",
     "1e3e629104b20595c411362f2cf62b12a4391e0d8444219853bcf52796b0bd4c"),
    (3, False, "plain",
     "c673436acf45caba00b3ef2e7042b44d0cbc122523d9138ef77f33560cdbce2f",
     "f8aa33e5834cd97bcd9c951ff8a0e933d5a776e48785f2c7e914f3693aef0988"),
    (3, False, "analysis",
     "c689ca16906e58b9313066e59cfd400800c8658e8925b85cac1b0bcc614c769a",
     "c43f4e9961247224ce35ecab9609cac55a296d72ca1adde9a8232a27dea56181"),
    (3, False, "locked",
     "290753ee8f094463a90d6c36bb7138b08668798274f217c42a8de057a87761f3",
     "8309fd64db0391f870a2185cb4177c60cf47cd49c7047db6981fce023cf6f775"),
    (4, False, "plain",
     "904f87ffb2a4c21dc193b32ae0f373334a3717e00307b7fcf4286303d51f1537",
     "9c0793f1770a8fef5b70acdcb945138742b3494a0d86da99f7f004f10edc7490"),
    (4, False, "analysis",
     "456010d1a1f36099b760a43c9bd1be921416da3bb53c41a687627360a3c67015",
     "4dc9695052fd5273e7736a2e3ad05069c86bf021b2027df2691a71f0cdf34aef"),
    (4, False, "locked",
     "f3eb6b57e1b219db6dc4fe563db60035b3432d27a714fcfd484d666623ad1376",
     "8463f0dfa3b3ef9d9982e9d4724f98c7e6af4aff5e5dbdf7c63027943c33a465"),
    (1, True, "plain",
     "43d2ca86265654746b07673723d208e63b07dd291e43ee6091d34c2b43eef284",
     "66b0c2a91b3a86e02719763e702f5e91d2b854476915d662f8ebebeaf094b370"),
    (1, True, "locked",
     "acc756115d0cd4a59604e045e214815aeed71037962b0ad72224504445a734f6",
     "bfbc77d43ae56b226669ea2f5a01bd8ee34fe0298ecd5aec58c610e8ce40df7f"),
    (2, True, "plain",
     "3cbaf22a215ff6ae06d73d2de16cdda218a4ebaf4f14efcfa363948d3191f702",
     "48b89b1762f618425368acd34b4928c3076274b9c29d049a6f8fa154ec7acbfc"),
    (2, True, "locked",
     "f92d3ae6ee147622fdb0cca17c58e2bc29e85023830de705ccd9abf4df5d29a1",
     "bc54a06a0831bd2732b9560572fda3a71ccec4008e4d25f5b7fc4771ee0386a7"),
    (3, True, "plain",
     "2760ddf8a669f5c71201443c1c51b88c3b69fad3c6b0b53fbd822ac5e304d443",
     "937b71808382859d14e1ce43412843f4a22cbcabef6a90a1f10d0f0a2681cb91"),
    (3, True, "locked",
     "b1674a2068094875a6a03aaecee59b6afca8f747700aa95f61e09b4f35887124",
     "249a60557f21d62bfe31e5b0211e4d8caf03c890ce48e39ae374ab30533ff57e"),
    (4, True, "plain",
     "8d73f511fbb77c40b3ae02ebd6088544cee580bc69541e32e6479eb5eb8a83d6",
     "582ace28843748e875f18a6434beb6ef43098306f7e49dd7cf7581b828d2b557"),
    (4, True, "locked",
     "017f4a55648866401bc3954075f0f04355125a736bbb6274856b487345712aa5",
     "2fdc0605b22b94836f8071880d2dc83a5f6928bdb66d1a33593f81a03f542226"),
])
def test_workflow_rebuilds_frozen_graph(
        graph_workflow_factory, version, single_agent, mode, frozen_hash, json_sha256):
    workflow_type = ImplementationService if version == 1 else DeliveryWorkflow

    def open_workflow():
        service = graph_workflow_factory(workflow_type, single_agent=single_agent,
            frozen_selection={"servers": []} if version >= 4 else None)
        if version >= 3:
            service.mission_source_baseline = {"commit": "a" * 40}
            service.mission_build_selection = {"configuration": "Release"}
        return service

    service = open_workflow()
    name = f"{version}/{'single' if single_agent else 'multi'}/{mode}"
    graph = frozen_graph(name)
    if mode != "plain":
        next_prompt = frozen_graph(f"{name}-prompt-v2")
        assert (next_prompt.definition_hash == graph.definition_hash) == single_agent
    service.runner.store.create_run("frozen", validate_graph(graph))
    service.events.close()
    reopened = open_workflow()
    restored = reopened.load_frozen_graph("frozen")
    recovery = reopened.runner.prepare_recovery("frozen", restored)
    assert recovery.token and recovery.blocked_reason is None
    for definition in (graph, restored):
        assert definition.definition_hash == frozen_hash
        assert content_sha256(definition.to_dict()) == json_sha256


@pytest.mark.parametrize("service_type,frozen_hash", [
    (ImplementationService, IMPLEMENTATION_ANALYSIS_V1),
    (DeliveryWorkflow, DELIVERY_ANALYSIS_V2),
])
def test_composition_identifies_approval_in_reordered_fragments(
        graph_workflow_factory, monkeypatch, service_type, frozen_hash):
    def move_approval_to_second(graph):
        approval = next(node for node in graph.nodes if node.node_id == "execution_approval")
        others = [node for node in graph.nodes if node.node_id != approval.node_id]
        return replace(graph, nodes=(others[0], approval, *others[1:]))

    workflow = graph_workflow_factory(service_type)
    analysis = workflow._analysis_for("frozen")
    analysis_request = request()
    version = 1 if service_type is ImplementationService else 2
    analysis_graph = move_approval_to_second(frozen_graph("standalone/v1"))
    execution_graph = move_approval_to_second(frozen_graph(f"{version}/multi/plain"))
    if service_type is ImplementationService:
        writer = frozen_graph("1/multi/analysis").node("implementer")
        monkeypatch.setattr(workflow, "_implementer_node", lambda *dependencies:
                            writer.with_dependencies(("execution_approval", *dependencies)))
    monkeypatch.setattr(analysis, "graph", lambda *args, **kwargs: analysis_graph)
    monkeypatch.setattr(workflow, "graph", lambda task_id: execution_graph)

    combined = workflow.build_analysis_graph("frozen", analysis_request)
    assert combined.definition_hash == frozen_hash


@pytest.mark.asyncio
async def test_standalone_analysis_runs_both_historical_prompt_generations(tmp_path, git_exe):
    root = repository(tmp_path, git_exe, {"Counter.cpp": b"int Counter::increment() {\nreturn ++n; }\n"})
    tasks = [(str(uuid4()), frozen_graph(f"standalone/{version}"), version) for version in ("v1", "v2")]
    original, _, events, gateway = await service_for(root, tmp_path)
    try:
        for task_id, graph, _ in tasks:
            original.runner.store.create_run(task_id, validate_graph(graph))
    finally:
        await gateway.aclose()
        events.close()
    reopened, provider, events, gateway = await service_for(root, tmp_path)
    try:
        for task_id, graph, _ in tasks:
            recovery = reopened.runner.prepare_recovery(task_id, graph)
            reopened.runner.confirm_recovery(task_id, graph, token=recovery.token, expected_revision=recovery.revision)
        results = await asyncio.gather(*(reopened.run(task_id, request()) for task_id, _, _ in tasks))
        assert provider.peak == 2
        plans = {}
        for stage, messages, _ in provider.seen:
            if stage == "plan":
                payload = json.loads(messages[1]["content"])
                plans[payload["task_spec"]["task_id"]] = (messages[0]["content"], payload["evidence"]["content"]["summary"])
        for result, (task_id, graph, version) in zip(results, tasks, strict=True):
            assert result.status is NodeStatus.AWAITING_HUMAN and result.definition_hash == graph.definition_hash
            prompt, summary = plans[task_id]
            assert sha256(prompt.encode()).hexdigest() == ORCHESTRATOR_STAGE_HASHES[
                f"orchestrator-prompt.{version}"]["generate_plan"]
            if version == "v1":
                assert summary == "Root Cause and Impact/Test evidence joined; original provenance retained in parent artifacts."
            else:
                assert "root_cause_analysis: Counter::increment updates the stored value." in summary
            assert reopened.approve(reopened.review(task_id))["valid"]
    finally:
        await gateway.aclose()
        events.close()


@pytest.mark.asyncio
async def test_standalone_locked_generalist_reaches_approval_on_its_frozen_graph(cpp_repo, rg_exe, tmp_path):
    graph = frozen_graph("standalone/single")
    task_id = str(uuid4())
    repo = Repository(cpp_repo, rg_exe)

    class Generalist:
        async def chat(self, messages, tools=None):
            if "Current stage: generalist_analysis" in messages[0]["content"]:
                return reply(evidence(repo).model_dump_json())
            assert "Current stage: generalist_plan" in messages[0]["content"]
            payload = json.loads(messages[1]["content"])
            return reply(json.dumps(plan_data(payload["task_spec"])))

        async def aclose(self):
            pass

    events = SqliteEventStore(tmp_path / "single.sqlite3")
    try:
        events.graphs.create_run(task_id, validate_graph(graph))
    finally:
        events.close()
    events = SqliteEventStore(tmp_path / "single.sqlite3")
    try:
        async with ModelGateway(configuration(), secret_resolver=lambda _: "offline",
                                provider_factory=lambda *_: Generalist()) as gateway:
            service = AnalysisService(events, repo, gateway, single_agent=True)
            recovery = service.runner.prepare_recovery(task_id, graph)
            service.runner.confirm_recovery(task_id, graph, token=recovery.token, expected_revision=recovery.revision)
            result = await service.run(task_id, request(), locked_task_spec=spec_data())
            assert result.status is NodeStatus.AWAITING_HUMAN and result.definition_hash == graph.definition_hash
            assert [row.prompt_version for row in gateway.accounting.snapshot()] == ["generalist-prompt.v1"] * 2
            assert service.approve(service.review(task_id))["valid"]
    finally:
        events.close()


@pytest.mark.asyncio
async def test_standalone_approval_and_revision_reject_changed_frozen_agent(cpp_repo, tmp_path):
    service, _, events, gateway = await service_for(cpp_repo, tmp_path)
    graph = frozen_graph("standalone/v2")
    task_id = str(uuid4())
    try:
        service.runner.store.create_run(task_id, validate_graph(graph))
        assert (await service.run(task_id, request())).status is NodeStatus.AWAITING_HUMAN
        review = service.review(task_id)
        spec = events.artifacts.get(review.task_spec_artifact_id).content
        plan = events.artifacts.get(review.plan_artifact_id).content
        payload = graph.to_dict()
        node = next(n for n in payload["nodes"] if n["node_id"] == "root_cause_analysis")
        node["agent_definition_hash"] = "a" * 64
        modified = GraphDefinition.from_dict(payload)
        events._db.execute("UPDATE task_graph_runs SET definition_json=?, definition_hash=? WHERE task_id=?",
                           (json.dumps(payload), modified.definition_hash, task_id))
        with pytest.raises(ForgePilotError, match="graph_definition"):
            service.approve(review)
        with pytest.raises(ForgePilotError, match="graph_definition"):
            service.revise(review, task_spec=spec, plan=plan)
        assert service.review(task_id) == review
        assert not events._db.execute("SELECT 1 FROM approvals").fetchone()
    finally:
        await gateway.aclose()
        events.close()


@pytest.mark.parametrize("change", ["authority", "writer-calls", "repair-time", "repair-input-tokens", "incomplete-legacy-limits"])
def test_self_consistent_tampered_historical_graph_cannot_resume(graph_workflow_factory, change):
    workflow = graph_workflow_factory(DeliveryWorkflow)
    payload = frozen_graph("2/multi/analysis-prompt-v2").to_dict()
    nodes = {node["node_id"]: node for node in payload["nodes"]}
    if change == "authority":
        nodes["root_cause_analysis"]["agent_definition_hash"] = nodes["implementer"]["agent_definition_hash"]
    elif change == "writer-calls":
        nodes["implementer"]["settings"]["limits"]["max_model_calls"] -= 1
    elif change.startswith("repair-"):
        key = "timeout_seconds" if change == "repair-time" else "max_input_tokens"
        nodes["repair_1"]["settings"]["limits"][key] -= 1
    else:
        del nodes["implementer"]["settings"]["limits"]["max_input_tokens"]
    # Persist even the attacker's matching outer digest, to exercise the trusted contract comparison.
    graph = GraphDefinition.from_dict(payload)
    workflow.runner.store.create_run("frozen", validate_graph(graph))
    if change == "authority":
        assert validate_graph(graph).analyst_fanout("root_cause_analysis") is None
    with pytest.raises(ForgePilotError, match="graph_definition"):
        workflow.load_frozen_graph("frozen")


@pytest.mark.parametrize("change", ["discarded-token-limit", "extra-edge-field"])
def test_full_historical_json_is_verified_before_conversion(graph_workflow_factory, change):
    workflow = graph_workflow_factory(DeliveryWorkflow)
    graph = frozen_graph("2/multi/plain")
    workflow.runner.store.create_run("frozen", validate_graph(graph))
    payload = graph.to_dict()
    if change == "discarded-token-limit":
        writer = next(node for node in payload["nodes"] if node["node_id"] == "implementer")
        writer["settings"]["limits"]["max_output_tokens"] -= 1
    else:
        payload["edges"][0]["extra"] = "must not disappear when parsing the frozen edge"
    workflow.events._db.execute("UPDATE task_graph_runs SET definition_json=? WHERE task_id='frozen'",
                                (json.dumps(payload),))
    with pytest.raises(ForgePilotError, match="graph_definition"):
        workflow.load_frozen_graph("frozen")


@pytest.mark.parametrize("single", [False, True])
def test_new_delivery_run_and_export_include_only_effective_limits(graph_workflow_factory, single):
    workflow = graph_workflow_factory(DeliveryWorkflow, single_agent=single)
    graph = workflow.build_analysis_graph("frozen", request(), locked_task_spec=spec_data())
    workflow.runner.store.create_run("frozen", validate_graph(graph))
    with workflow.events._transaction():
        append_mission_event(workflow.events, "frozen", "task.created", {
            "orchestration_mode": "single_agent" if single else "multi_agent"})
    export = MissionService(TaskHost(lambda _: None, store=workflow.events)).graph("frozen")
    stored = workflow.events.missions.get_graph_run("frozen")["definition_json"]
    assert export["definition"] == json.loads(stored) == graph.to_dict()
    if not single:
        for definition in (graph, frozen_graph("standalone/v1"), frozen_graph("standalone/v2")):
            checked = validate_graph(definition)
            for analyst in ("root_cause_analysis", "impact_test_analysis"):
                assert checked.analyst_fanout(analyst) == "analyst_fanout"
    for text in (stored, json.dumps(export)):
        assert "max_input_tokens" not in text and "max_output_tokens" not in text
    for node_id in ("implementer", "repair_1", "repair_2", "repair_3"):
        assert set(graph.node(node_id).settings["limits"]) == {"max_model_calls", "max_tool_calls", "timeout_seconds"}


@pytest.mark.asyncio
@pytest.mark.parametrize("expanded_scope", [False, True], ids=["original-approval", "paused-with-spent-call"])
async def test_historical_approved_writer_restarts_from_checkpoint(
        tmp_path, committed_repo, git_exe, monkeypatch, expanded_scope):
    # The original host restricted both active and retired fields on this writer.
    graph = frozen_graph("custom-writer")
    limits = AgentLimits(max_model_calls=3, max_tool_calls=40, timeout_seconds=900)
    ask = reply(json.dumps({"status": "awaiting_human", "summary": "Need header", "scope_expansion": {
        "files": [{"path": "worker.hpp", "reason": "Declare the worker API", "plan_step_id": "STEP-1",
                   "acceptance_criteria_ids": ["AC-1"]}]}}))
    authority = json.loads((Path(__file__).with_name("fixtures") / "approved_writer_484de11.json").read_text())
    review = authority["review"]
    with monkeypatch.context() as old_host:
        old_host.setattr("test_implementation_workflow.uuid4", lambda: review["task_id"])
        artifact_ids = iter((review["task_spec_artifact_id"], review["plan_artifact_id"]))
        old_host.setattr("forgepilot.artifacts.validation.uuid4", lambda: next(artifact_ids))
        old_host.setattr(ImplementationService, "graph", lambda self, task_id=None: graph)
        responses = [ask, patch(), completed()] if expanded_scope else [patch(), completed()]
        case = await make_case(tmp_path, committed_repo, git_exe, responses, limits=limits)
    try:
        assert asdict(case.review) == review
        assert graph.definition_hash == authority["graph_hash"]
        if expanded_scope:
            assert (await case.service.approve(case.review)).status is NodeStatus.AWAITING_HUMAN
            assert len(case.provider.seen) == 1
            preview = case.service.scope_expansions.preview(case.task_id)
        else:
            # Stop immediately after approve_human durably publishes its checkpoint and decision.
            runner = case.service.runner
            with monkeypatch.context() as stop:
                stop.setattr(runner, "run", lambda task_id, graph: runner.store.snapshot(task_id))
                await case.service.approve(case.review)
            assert not case.provider.seen
        original_grant = dict(case.events._db.execute("SELECT * FROM approvals").fetchone())
        checkpoint, = case.checkpoints()
        assert checkpoint.checkpoint_type == "plan_approved"
        assert checkpoint.checkpoint_id == authority["checkpoint_id"]
        assert checkpoint.idempotency_key == authority["idempotency_key"]
        database, artifact_root = case.events.path, case.events.artifacts.root
        case.events.close()

        case.manager = WorkspaceManager(case.manager.root, git_executable=git_exe)
        case.events = SqliteEventStore(database, workspace_backend=case.manager, artifact_root=artifact_root)
        case.service = ImplementationService(case.events, case.manager, case.gateway, limits=limits)
        assert case.service.load_frozen_graph(case.task_id).to_dict() == graph.to_dict()
        assert case.checkpoints() == (checkpoint,)
        assert dict(case.events._db.execute("SELECT * FROM approvals").fetchone()) == original_grant
        if expanded_scope:
            assert case.service.scope_expansions.preview(case.task_id) == preview
            assert preview["checkpoint_id"] == checkpoint.checkpoint_id
            case.service.scope_expansions.decide(case.task_id, approved=True, expected_revision=preview["revision"],
                before_approve=case.service.restore_scope_checkpoint,
                **{key: preview[key] for key in ("task_spec_hash", "plan_hash", "scope_hash")})
        else:
            recovery = case.service.runner.prepare_recovery(case.task_id, graph)
            assert recovery.blocked_reason is None and recovery.requires_confirmation
            case.service.runner.confirm_recovery(case.task_id, graph, token=recovery.token,
                                                 expected_revision=recovery.revision)
        result = await case.service.run(case.task_id)
        writer = next(node for node in result.nodes if node.node_id == "implementer")
        assert result.status is NodeStatus.SUCCEEDED and writer.attempt == (2 if expanded_scope else 1)
        assert writer.result.metrics.model_calls == len(case.provider.seen) == (3 if expanded_scope else 2)
        assert case.service._budgets[case.task_id, "implementer"].max_model_calls == 3
        assert (case.worktree / "source.txt").read_bytes() == b"implemented source\n"
        assert case.checkpoints()[0] == checkpoint
        old_grant = dict(case.events._db.execute("SELECT * FROM approvals WHERE approval_type='execution'").fetchone())
        if expanded_scope:
            assert old_grant["status"] == "invalidated" and old_grant["invalidation_reason"] == "approved_objects_changed"
            for key in ("approval_id", "task_spec_hash", "plan_hash", "scope_hash"):
                assert old_grant[key] == original_grant[key]
        else:
            assert old_grant == original_grant
            assert case.events._db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 1
    finally:
        await close_case(case)
