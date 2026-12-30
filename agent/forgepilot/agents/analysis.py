"""Read-only project analysis followed by one reviewed specification and plan.

The synchronous durable graph runs on worker threads; all model and tool I/O
stays on the caller's one asyncio loop. No chat history or memory is accepted.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import replace
import json
import re

from pydantic import Field

from ..artifacts.models import DataPolicy, EvidenceBundle, ExecutionPlan, TaskSpec, TestPolicy
from ..artifacts.store import ArtifactStorageError
from ..artifacts.validation import ArtifactRelationshipError, create_artifact
from ..errors import ForgePilotError, node_failure_reason
from ..mission_observability import model_call, tool_call, validate_tool
from ..models.accounting import ModelBudget
from ..models.errors import category_of
from ..models.routing import route_uses_cloud
from ..orchestration.analysis_review import AnalysisReviewStore
from ..orchestration.frozen_graph import read_frozen_graph
from ..orchestration.graph import validate_graph
from ..orchestration.models import GraphDefinition, NodeDefinition, NodeMetrics, NodeResult, NodeStatus, NodeType, FailureKind, _plain_json
from ..orchestration.node_handlers import HandlerRegistry, NodeExecutionError
from ..orchestration.runner import GraphRunner
from ..orchestration.storage import GraphStorage
from ..orchestration.execution import coordinator_for_storage
from ..skills.selection import check_skill_budget, skill_manifest_sha256, skill_reference_payload, skills_for_stage
from .definitions import AgentRole
from .registry import AgentRegistry
from .prompts import get_prompt
from .contracts import (
    DraftTaskSpecInput, TaskProposal, output_schema, validate_evidence_bundle, validate_execution_plan, validate_task_spec,
)
from .analysis_tools import AnalysisToolRegistry, build_analysis_registry, validate_evidence
from .project_context import is_bootstrap
from .workflow_graphs import (
    ANALYSIS_REQUEST_NODES, LEGACY_ORDINARY_ANALYSIS_IDS, analysis_evidence_node, analysis_request_node,
    verify_workflow_graph,
)


class AnalysisRequest(DraftTaskSpecInput):
    data_policy: DataPolicy = DataPolicy()
    language: str = Field(default="zh-CN", min_length=1, max_length=32)


STAGES = {
    "analyze_task": ("task-analyst.v1", EvidenceBundle),
    "plan_task": ("orchestrator.v2", TaskProposal),
    "draft_task_spec": ("orchestrator.v1", TaskSpec),
    "root_cause_analysis": ("root-cause-analyst.v1", EvidenceBundle),
    "impact_test_analysis": ("impact-test-analyst.v1", EvidenceBundle),
    "generate_plan": ("orchestrator.v1", ExecutionPlan),
    "generalist_analysis": ("generalist.v1", EvidenceBundle),
    "generalist_plan": ("generalist.v1", ExecutionPlan),
}
_PLAN_STAGES = {"plan_task", "generate_plan", "generalist_plan"}
_MANUAL_CUE = re.compile(
    r"人工|手动|手工|亲自|目视|肉眼|由我|我来|用户验收|测试人员"
    r"|\b(?:manual(?:ly)?|human|by hand|personally|visually|a person|user acceptance|tester|I will|I'll)\b", re.I)
_MANUAL_DENIAL = re.compile(
    r"(?:无需|无须|不必|不用|不要|不需要|禁止)\s*(?:人工|手动|手工)"
    r"|\b(?:no(?: need (?:for|to))?|not|don't|never|without)\s+(?:manual(?:ly)?|human)\b"
    r"|\bmanual (?:acceptance|verification|testing) (?:is )?not (?:required|needed)\b", re.I)

SKILL_STAGE_ROLES: dict[str, AgentRole] = {
    "analyze_task": "task_analyst",
    "root_cause_analysis": "root_cause_analyst",
    "impact_test_analysis": "impact_test_analyst",
}


def _bootstrap_guidance(stage):
    guidance = (
        "The host has frozen project_context.mode=bootstrap against the initial file inventory. "
        "Preserve files listed in initial_file_hashes byte for byte. There are no existing business sources or tests. "
        "Use the requirement and task context to propose initialization. "
        "Do not invent file citations or request read/search tools. Planned paths are proposals, not evidence. "
        "Keep unknown dependencies or host capabilities explicit as assumptions and risks. "
        "Use minimal unconditional CMake targets and test registration: enable_testing() and add_test(). "
        "The integrity policy rejects new CMake control flow, including if(MSVC), if(BUILD_TESTING), "
        "loops, functions and macros. Use compiler defaults without optional warning branches or test gates. "
        "Tests must report failure through a nonzero exit code, including Release builds. "
    )
    if stage == "draft_task_spec":
        return guidance + (
            "Describe the requested new project behavior, minimal allowed implementation/build/test paths, "
            "and observable build and test acceptance criteria. Do not assume a Qt demo or existing code."
        )
    if stage in _PLAN_STAGES:
        instruction = (
            "Use the request and analysis summary to specify the new project and plan its files, "
            "dependencies, build setup, tests and observable acceptance criteria."
            if stage == "plan_task" else
            "Use both independent analyst summaries in the joined EvidenceBundle to plan concrete new files, "
            "dependencies, build setup, tests and acceptance verification within the frozen TaskSpec scope."
        )
        return guidance + instruction + (
            " Every step creating test files or test build configuration must set adds_tests=true. "
            "List every file to create as an exact expected_files path. Keep preserved files outside the write plan."
        )
    focus = {
        "analyze_task": "Recommend a minimal project layout, entry point, dependencies, build and test strategy.",
        "root_cause_analysis": "Analyze the minimal project structure, entry point, core implementation organization and dependencies.",
    }.get(stage, "Analyze build configuration, the testing strategy and concrete acceptance verification methods.")
    return guidance + focus + (
        ' Return exactly one JSON object with only these top-level keys: {"items": [], "summary": "..."}. '
        "Keep summary a nonempty string containing concise design recommendations, targeting at most 1200 "
        "characters to stay safely within the strict 2048-character schema limit. "
        "Do not add Markdown fences, extra keys, citations or proposed files as evidence items. "
        "For this initial baseline, the initialization instructions replace the ordinary instructions "
        "to inspect existing files and return cited evidence items."
    )


def _skill_targets(skills, combined):
    if combined and skills:
        return {"analyze_task"}
    return {stage for skill in skills for stage in skill.content.stages}


def validate_skill_routes(workflow, skills, data_policy, *, combined=True):
    """Check the actual analyst roles and all provider candidates before admission or use."""
    for stage in sorted(_skill_targets(skills, combined)):
        expected_role = SKILL_STAGE_ROLES.get(stage)
        if getattr(workflow, "single_agent", False) or expected_role is None:
            raise ForgePilotError("skill_stage_unavailable", f"No read-only skill target for {stage}")
        try:
            definition = workflow.agents.get(STAGES[stage][0])
        except (AttributeError, KeyError):
            raise ForgePilotError("skill_stage_unavailable", f"Missing skill target for {stage}") from None
        if definition.role != expected_role:
            raise ForgePilotError("skill_stage_unavailable", f"Wrong analyst role for {stage}")
        try:
            route = workflow.gateway.router.validate_agent(definition)
        except (AttributeError, ForgePilotError):
            raise ForgePilotError("skill_route_denied", f"Skill requires a valid model route for {stage}") from None
        if combined:
            check_skill_budget(skills, stage)
        local_only = any(skill.content.usage_scope == "local_only" for skill in skills_for_stage(skills, stage))
        if (local_only or not data_policy.cloud_model_allowed) and route_uses_cloud(route):
            raise ForgePilotError("skill_route_denied", f"Skill requires local primary and fallback models for {stage}")


def validate_skill_bindings(graph, skills, *, error_code="skill_stage_unavailable"):
    """Every selected stage must be bound to its designated analyst handler and manifest."""
    stages = _skill_targets(skills, any(node.node_id == "analyze_task" for node in graph.nodes))
    bound = [node for node in graph.nodes if "skill_manifest_sha256" in node.settings]
    digest = skill_manifest_sha256(skills)
    if ({node.node_id for node in bound} != stages
            or any(node.node_type != NodeType.AGENT or node.handler != node.node_id
                   or node.agent_id != STAGES[node.node_id][0]
                   or node.settings["skill_manifest_sha256"] != digest for node in bound)):
        raise ForgePilotError(error_code, "Frozen skill manifest or target analyst differs from the graph")


def stored_graph_skills(events, task_id, graph):
    metadata = events.missions.metadata(task_id) if events.missions.is_admitted(task_id) else {}
    marked = any("skill_manifest_sha256" in node.settings for node in graph.nodes)
    if not marked and "skill_manifest_sha256" not in metadata and not metadata.get("selected_skills"):
        return ()
    digest = metadata.get("skill_manifest_sha256")
    if not digest:
        raise ForgePilotError("skill_snapshot_invalid", "Missing frozen Mission skill manifest")
    skills = events.skills.load_frozen(task_id, digest)
    validate_skill_bindings(graph, skills, error_code="skill_snapshot_invalid")
    return skills


class AnalysisService:
    """Backend entry point; stops at the single execution approval gate.

    gateway must be the shared ModelGateway (inject fake providers in tests).
    approved_mcp / approved_server_ids are trusted user-selection state, never
    parsed from a model, repository text, chat memory, or server descriptions.
    """

    def __init__(self, event_store, repository, gateway, *, retrieval=None,
                 intelligence=None, approved_mcp=(), approved_server_ids=(), policy=None,
                 single_agent=False, graph_storage: GraphStorage | None = None, task_id=None, load_review_graph=None):
        self.events, self.repository, self.gateway = event_store, repository, gateway
        self.retrieval, self.intelligence = retrieval, intelligence
        self.approved_mcp = tuple(approved_mcp)
        self.approved_server_ids = tuple(approved_server_ids)
        self.single_agent = single_agent
        self._load_review_graph = load_review_graph or self._standalone_review_graph
        graph = self._stored_graph(task_id) if task_id is not None else None
        self._legacy_analysis = graph is not None and graph.graph_id in LEGACY_ORDINARY_ANALYSIS_IDS
        self.agents = AgentRegistry.for_analysis(graph, include_generalist=single_agent)
        self.reviews = AnalysisReviewStore(event_store)
        handlers = {stage: self._agent_handler for stage in STAGES}
        handlers["locked_task_spec"] = self._locked_task_spec
        handlers.update(join_evidence=self._join, execution_approval=self._gate)
        self.runner = GraphRunner(event_store.graph_storage if graph_storage is None else graph_storage,
                                  HandlerRegistry(handlers), policy=policy,
                                  workspace_backend=event_store.workspace_backend,
                                  coordinator=coordinator_for_storage(event_store),
                                  check_replay_budget=self.check_replay_budget)
        self._loop = None
        self._budgets = {}
        self._receipts = {}
        self._active_agents: dict[str, AgentRegistry] = {}
        self._pending = {}
        self._cancel_requests = set()

    def run_node(self, context, loop):
        """Run a composed analysis node on the host's model event loop."""
        if self._loop is not None and self._loop is not loop:
            raise ForgePilotError("analysis_loop", "AnalysisService must use one event loop")
        self._loop = loop
        return self.runner.handlers.resolve(context.node)(context)

    def graph(self, request, *, locked_task_spec=None, allow_locked_test_scope=False, skills=()):
        return self._graph(self.agents, request, locked_task_spec=locked_task_spec,
                           allow_locked_test_scope=allow_locked_test_scope, skills=skills, legacy=self._legacy_analysis)

    def _graph(self, agents, request, *, locked_task_spec, allow_locked_test_scope=False, skills=(), legacy=False):
        request = AnalysisRequest.model_validate(request)
        if allow_locked_test_scope and locked_task_spec is None:
            raise ForgePilotError("policy_denied", "Editable test scope requires a locked TaskSpec")
        if locked_task_spec is not None:
            locked_task_spec = validate_task_spec(locked_task_spec)
            if (locked_task_spec.repository != request.repository
                    or locked_task_spec.data_policy != request.data_policy):
                raise ForgePilotError("policy_denied", "Locked TaskSpec changed trusted repository or data policy")
            self._validate_test_policy(locked_task_spec, allow_locked_test_scope=allow_locked_test_scope)
        if self.single_agent and locked_task_spec is None:
            raise ForgePilotError("policy_denied", "Single-Agent baseline requires a locked TaskSpec")

        def agent(stage, dependencies):
            definition = agents.get(STAGES[stage][0])
            self.gateway.router.validate_agent(definition)
            settings = {"request": request.model_dump(mode="json")} if stage in ANALYSIS_REQUEST_NODES else {}
            if skills_for_stage(skills, stage):
                settings["skill_manifest_sha256"] = skill_manifest_sha256(skills)
            return NodeDefinition(stage, NodeType.AGENT, stage, dependencies=dependencies,
                agent_id=definition.agent_id, agent_definition_hash=definition.definition_hash, settings=settings)

        if locked_task_spec is None and not legacy:
            return GraphDefinition("task-analysis.v2", 2, (
                agent("analyze_task", ()),
                agent("plan_task", ("analyze_task",)),
                NodeDefinition("execution_approval", NodeType.HUMAN_GATE, "execution_approval",
                    dependencies=("analyze_task", "plan_task")),
            ))

        # Locked specifications and historical runs retain their original graph and prompts.
        draft = (agent("draft_task_spec", ()) if locked_task_spec is None else
                 NodeDefinition("draft_task_spec", NodeType.DETERMINISTIC, "locked_task_spec",
                     settings={"request": request.model_dump(mode="json"),
                               "task_spec": locked_task_spec.model_dump(mode="json"),
                               "allow_locked_test_scope": allow_locked_test_scope}))
        if self.single_agent:
            return GraphDefinition("task-analysis-single-locked.v1", 1, (
                draft,
                agent("generalist_analysis", ("draft_task_spec",)),
                NodeDefinition("join_evidence", NodeType.JOIN, "join_evidence",
                    dependencies=("generalist_analysis",)),
                agent("generalist_plan", ("draft_task_spec", "join_evidence")),
                NodeDefinition("execution_approval", NodeType.HUMAN_GATE, "execution_approval",
                    dependencies=("draft_task_spec", "join_evidence", "generalist_plan")),
            ))
        return GraphDefinition("task-analysis-locked.v1" if locked_task_spec is not None else "task-analysis.v1", 1, (
            draft,
            NodeDefinition("analyst_fanout", NodeType.PARALLEL_FANOUT, "parallel_fanout", dependencies=("draft_task_spec",)),
            agent("root_cause_analysis", ("analyst_fanout",)),
            agent("impact_test_analysis", ("analyst_fanout",)),
            NodeDefinition("join_evidence", NodeType.JOIN, "join_evidence", dependencies=("root_cause_analysis", "impact_test_analysis")),
            agent("generate_plan", ("draft_task_spec", "join_evidence")),
            NodeDefinition("execution_approval", NodeType.HUMAN_GATE, "execution_approval",
                dependencies=("draft_task_spec", "join_evidence", "generate_plan")),
        ))

    async def run(self, task_id, request, *, locked_task_spec=None):
        return await self._run_worker(task_id, request, locked_task_spec, self.runner.run)

    def _locked_task_spec(self, context):
        """Publish a caller-supplied frozen TaskSpec without a model draft call.

        This handler is reachable only from an internally constructed graph. The
        persisted settings and Graph definition hash bind the exact input across
        restart, while normal missions still use the model-drafted path.
        """
        request = AnalysisRequest.model_validate(_plain_json(context.node.settings["request"]))
        spec = validate_task_spec(_plain_json(context.node.settings["task_spec"]))
        if spec.repository != request.repository or spec.data_policy != request.data_policy:
            raise ForgePilotError("policy_denied", "Locked TaskSpec changed trusted repository or data policy")
        self._validate_test_policy(spec, allow_locked_test_scope=bool(
            context.node.settings.get("allow_locked_test_scope", False)))
        artifact = create_artifact(task_id=context.task_id, producer="orchestrator.v1",
            producer_node="draft_task_spec", content=spec)
        with self.events.missions.consistent_view():
            if context.is_cancelled():
                return NodeResult(NodeStatus.CANCELLED)
            self.events.artifacts.put(artifact)
        return NodeResult(NodeStatus.SUCCEEDED, output_artifact_ids=(artifact.artifact_id,),
                          decision_summary="Frozen TaskSpec validated")

    async def retry(self, task_id, request, node_id, *, expected_revision, locked_task_spec=None):
        return await self._run_worker(task_id, request, locked_task_spec, self.runner.retry,
                                      node_id, expected_revision=expected_revision)

    async def _run_worker(self, task_id, request, locked_task_spec, operation, *args, **kwargs):
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise ForgePilotError("analysis_loop", "AnalysisService must use one event loop")
        if task_id in self._active_agents:
            raise ForgePilotError("graph_conflict", "Analysis is already running")
        frozen = self._stored_graph(task_id)
        agents = AgentRegistry.for_analysis(frozen, include_generalist=self.single_agent)
        skills = stored_graph_skills(self.events, task_id, frozen) if frozen is not None else ()
        graph = self._graph(agents, request, locked_task_spec=locked_task_spec, skills=skills,
                            legacy=frozen is not None and frozen.graph_id in LEGACY_ORDINARY_ANALYSIS_IDS)
        if frozen is not None:
            graph = verify_workflow_graph(frozen, graph, "Persisted analysis definition changed")
        self._loop = loop
        self._active_agents[task_id] = agents
        worker = asyncio.create_task(asyncio.to_thread(operation, task_id, graph, *args, **kwargs))
        try:
            result = await asyncio.shield(worker)
            await self.drain(task_id)
            return result
        except asyncio.CancelledError:
            # Publish cancellation before draining workers; no late Artifact may
            # be published and no join/approval runs after cancellation.
            self._cancel_requests.add(task_id)
            with self.events.missions.consistent_view():
                try:
                    snapshot = self.runner.store.snapshot(task_id)
                    self.runner.cancel(task_id, expected_revision=snapshot.revision)
                except ForgePilotError as exc:
                    if exc.code != "unknown_graph":
                        raise
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
            worker.result()
            await self.drain(task_id)
            raise
        finally:
            del self._active_agents[task_id]

    def cancel(self, task_id, *, expected_revision):
        return self.runner.cancel(task_id, expected_revision=expected_revision)

    async def drain(self, task_id):
        pending = tuple(self._pending.get(task_id, ()))
        if pending:
            drain = asyncio.gather(*pending, return_exceptions=True)
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    continue

    async def _tracked_agent(self, context):
        task = asyncio.current_task()
        self._pending.setdefault(context.task_id, set()).add(task)
        try:
            return await self._agent(context)
        finally:
            self._pending[context.task_id].discard(task)

    def _agent_handler(self, context):
        original_cancelled = context.is_cancelled
        context = replace(context, is_cancelled=lambda: context.task_id in self._cancel_requests or original_cancelled())
        previous = self._budgets.get((context.task_id, context.node.node_id))
        before = (previous.model_calls, previous.tool_calls, previous.input_tokens + previous.output_tokens) if previous else (0, 0, 0)
        future = asyncio.run_coroutine_threadsafe(self._tracked_agent(context), self._loop)
        try:
            while True:
                try:
                    return future.result(timeout=0.05)
                except FutureTimeout:
                    if context.is_cancelled():
                        future.cancel()
                        return NodeResult(NodeStatus.CANCELLED, decision_summary="Analysis cancelled")
        except ArtifactStorageError:
            raise
        except ForgePilotError as exc:
            category = category_of(exc)
            kind = (FailureKind.REPOSITORY_CONFLICT if exc.code in {"evidence_stale", "stale_evidence"}
                    else FailureKind.MODEL_TRANSIENT if category in {"network", "server"}
                    else FailureKind.MODEL_RATE_LIMIT if category == "rate_limit"
                    else FailureKind.TOOL_POLICY_VIOLATION if category in {"policy", "permission", "authentication"}
                    else FailureKind.MODEL_CONTRACT_VIOLATION)
            return self._failed(context, kind, exc, before)
        except (ValueError, TypeError):
            return self._failed(context, FailureKind.MODEL_CONTRACT_VIOLATION,
                                ForgePilotError("analysis_contract", "Invalid analysis output"), before)

    def _failed(self, context, kind, error, before):
        budget = self._budgets.get((context.task_id, context.node.node_id))
        metrics = NodeMetrics() if budget is None else NodeMetrics(
            model_calls=budget.model_calls-before[0], tool_calls=budget.tool_calls-before[1],
            total_tokens=budget.input_tokens+budget.output_tokens-before[2])
        return NodeResult(NodeStatus.FAILED, failure_kind=kind, error_summary=error.code,
                          decision_summary=node_failure_reason(error), metrics=metrics)

    def check_replay_budget(self, task_id, node, previous_attempt):
        if previous_attempt and node.handler in STAGES:
            budget = self._budgets.get((task_id, node.node_id))
            if budget is None:
                raise ForgePilotError("llm_budget", "Restarted analysis requires a new task budget")
            budget.check_model_call()

    def _budget_for(self, context, definition):
        key = (context.task_id, context.node.node_id)
        self.check_replay_budget(context.task_id, context.node, context.attempt - 1)
        if key not in self._budgets:
            self._budgets[key] = ModelBudget.from_limits(definition.limits)
        return self._budgets[key]

    def _inputs(self, context, content_type):
        artifacts = [self.events.artifacts.get(item) for item in context.input_artifact_ids]
        if any(item.task_id != context.task_id for item in artifacts):
            raise ForgePilotError("artifact_scope", "Analysis inputs belong to another task")
        return [item for item in artifacts if isinstance(item.content, content_type)]

    def _stored_graph(self, task_id):
        try:
            run = self.events.missions.get_graph_run(task_id)
        except ForgePilotError as exc:
            if exc.code != "unknown_graph":
                raise
            return None
        return read_frozen_graph(run)

    def _request(self, task_id):
        graph = self._stored_graph(task_id)
        node = analysis_request_node(graph) if graph is not None else None
        return AnalysisRequest.model_validate(_plain_json(node.settings["request"])) if node else None

    def project_context(self, task_id):
        """Only the host-frozen request can select the analysis mode."""
        request = self._request(task_id)
        return request.project_context if request else None

    def _task_proposal(self, context, request, message):
        proposal = json.loads(message.content)
        fields = proposal["task_spec"]
        # A verbatim objective or layout constraint alone is not a request
        # for human evidence. Keep the full clause to catch negated requests.
        for criterion in fields["acceptance_criteria"]:
            if criterion["verification"] == "manual":
                quote = criterion.pop("manual_request", "").strip().rstrip("，,。.;；!?！？")
                boundary = r"[，,。;；!?！？\n]|\.(?=\s|$)"
                if (not quote or _MANUAL_DENIAL.search(quote)
                        or (request.language.split("-")[0] in {"zh", "en"} and not _MANUAL_CUE.search(quote))
                        or not re.search(rf"(?:^|{boundary})\s*{re.escape(quote)}\s*(?:{boundary}|$)", request.request)):
                    raise ArtifactRelationshipError(
                        "For manual_request quote the complete user clause explicitly requiring human verification. "
                        "Do not invent manual steps for behavior covered by tests or diff inspection.")
        if request.requested_task_type is not None:
            fields["task_type"] = request.requested_task_type
        spec = validate_task_spec({**fields, "repository": request.repository,
                                   "data_policy": request.data_policy, "test_policy": TestPolicy()})
        self._validate_test_policy(spec)
        artifact = create_artifact(task_id=context.task_id, producer=context.node.agent_id,
            producer_node=context.node.node_id, parent_artifact_ids=context.input_artifact_ids, content=spec)
        methods = {item.id: item.verification for item in spec.acceptance_criteria}
        for step in proposal["execution_plan"]["steps"]:
            if "verification" not in step:
                ids = step["acceptance_criteria_ids"]
                if set(ids) - methods.keys():
                    raise ArtifactRelationshipError("Step references an unknown acceptance criterion")
                step["verification"] = list(dict.fromkeys(methods[key] for key in ids))
        plan = ExecutionPlan.model_validate({**proposal["execution_plan"],
                                             "task_spec_artifact_id": artifact.artifact_id})
        return artifact, plan

    async def _agent(self, context):
        stage = context.node.node_id
        agents = self._active_agents.get(context.task_id, self.agents)
        definition = agents.get(context.node.agent_id or STAGES[stage][0])
        request = self._request(context.task_id)
        project_context = request.project_context
        bootstrap = is_bootstrap(project_context)
        schema = output_schema(stage, project_context=project_context,
                               requested_task_type=request.requested_task_type if stage == "plan_task" else None)
        spec_artifact = None
        if stage in {"analyze_task", "plan_task", "draft_task_spec"}:
            excluded = {"repository", "data_policy"} if stage != "draft_task_spec" else set()
            payload = request.model_dump(mode="json", exclude=excluded)
            data_policy = request.data_policy
            if stage == "draft_task_spec":
                schema["properties"]["data_policy"] = {"const": data_policy.model_dump(mode="json")}
                schema["properties"]["repository"] = {"const": request.repository.model_dump(mode="json")}
                if request.requested_task_type is not None:
                    schema["properties"]["task_type"] = {"const": request.requested_task_type}
        else:
            specs = self._inputs(context, TaskSpec)
            if len(specs) != 1:
                raise ValueError("Expected exactly one TaskSpec")
            spec_artifact = specs[0]
            data_policy = spec_artifact.content.data_policy
            payload = {"task_spec": spec_artifact.model_dump(mode="json")}
            if stage in {"generate_plan", "generalist_plan"}:
                schema = output_schema(stage, task_spec=spec_artifact.content)
                schema["properties"]["task_spec_artifact_id"] = {"const": spec_artifact.artifact_id}
        if stage in _PLAN_STAGES:
            evidence = self._inputs(context, EvidenceBundle)
            if len(evidence) != 1:
                raise ValueError("Expected exactly one EvidenceBundle")
            self.verify_evidence(context.task_id, evidence[0].content)
            bundle = evidence[0].content if stage == "plan_task" else evidence[0]
            payload["evidence"] = bundle.model_dump(mode="json")
        if bootstrap and spec_artifact is not None:
            payload["project_context"] = project_context.model_dump(mode="json")
        self._check_data_route(definition, data_policy)
        stage_skills = ()
        if "skill_manifest_sha256" in context.node.settings:
            skills = self.events.skills.load_frozen(context.task_id, context.node.settings["skill_manifest_sha256"])
            stage_skills = skills_for_stage(skills, stage)
            if not stage_skills:
                raise ForgePilotError("skill_snapshot_invalid", f"Missing frozen skill guidance for {stage}")
            validate_skill_routes(self, stage_skills, data_policy, combined=stage == "analyze_task")
            payload.update(skill_reference_payload(stage_skills, stage))
        key = (context.task_id, stage)
        # Retries spend the same cumulative node budget. Restart recovery is
        # explicit and never resumes an unaccounted model stream.
        budget = self._budget_for(context, definition)
        client = self.gateway.for_agent(definition, budget=budget)
        messages = [{"role": "system", "content": get_prompt(definition.agent_id, stage,
                                                            prompt_version=definition.prompt_version)},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}]
        if bootstrap:
            messages.insert(1, {"role": "system", "content": _bootstrap_guidance(stage)})
        if stage in {"generate_plan", "generalist_plan"}:
            criteria = spec_artifact.content.acceptance_criteria
            messages.append({"role": "user", "content": (
                "Return only one JSON object with exactly task_spec_artifact_id, steps, summary. "
                f"task_spec_artifact_id must be {spec_artifact.artifact_id}. "
                "Each step must have exactly step_id (STEP-1 etc.), owner, "
                "depends_on (array), expected_files (array of concrete repository-relative files "
                "to edit), action, verification (array), risk, adds_tests (boolean), and "
                "acceptance_criteria_ids (array). Assign steps that edit files or add tests to implementer. "
                "List each new test file in expected_files and set adds_tests=true on its step. "
                "A verification-only step may use validator with empty expected_files and adds_tests=false. "
                "A single step is sufficient for a small fix. "
                "Cover every criterion with its exact verification method; the required pairs are "
                + json.dumps([(item.id, item.verification) for item in criteria]) + ". "
                "Do not plan changes to read-only existing tests or forbidden files. No Markdown."
            )})
        before = (budget.model_calls, budget.tool_calls, budget.input_tokens + budget.output_tokens)
        # A generalist never receives writer tools during analysis, nor the
        # analyst-only extras during planning. The same reviewed stage tools
        # are available to the corresponding multi-Agent nodes.
        capabilities = (() if bootstrap or stage == "draft_task_spec" else
                        agents.get("root-cause-analyst.v1").capabilities
                        if stage == "generalist_analysis" else
                        agents.get("orchestrator.v1").capabilities
                        if stage == "generalist_plan" else definition.capabilities)
        if capabilities:
            mcp_enabled = STAGES[stage][1] is EvidenceBundle and data_policy.external_mcp_allowed
            registry = build_analysis_registry(self.repository, role=definition.role,
                retrieval=self._retrieval_for(data_policy), intelligence=self.intelligence,
                approved_mcp=self.approved_mcp if mcp_enabled else (),
                approved_server_ids=self.approved_server_ids if mcp_enabled else (),
                external_mcp_allowed=data_policy.external_mcp_allowed,
                redactor=self.gateway.redactor)
        else:
            registry = AnalysisToolRegistry(self.repository, role=definition.role, redactor=self.gateway.redactor)
        with registry.as_capabilities(capabilities):
            tools = registry.get_specs()
            read_refs = {}
            dispatch = {}
            if stage_skills:
                dispatch["on_dispatch"] = lambda: self.events.skills.record_injection(
                    context.task_id, stage, context.attempt, stage_skills)
            while True:
                if context.is_cancelled():
                    return NodeResult(NodeStatus.CANCELLED)
                response = await model_call(self.events, context, definition, client,
                                            messages, tools, output_schema=schema, **dispatch)
                dispatch.clear()
                if not response.message.tool_calls:
                    break
                messages.append(response.message.model_dump(exclude={"content"}))
                # Validate the whole batch before dispatch. Even if a provider
                # returns a forbidden call, it never reaches an adapter.
                try:
                    checked = [validate_tool(self.events, context, registry, call.function.name,
                                             call.function.arguments, capabilities=capabilities)
                               for call in response.message.tool_calls]
                except ForgePilotError as exc:
                    if exc.code not in {"repository_path", "repository_boundary"}:
                        raise
                    # No tool in this batch has run. Return a bounded, generic
                    # correction to the model without relaxing path validation.
                    for call in response.message.tool_calls:
                        messages.append({"role": "tool", "tool_call_id": call.id,
                                         "content": "Invalid path. Use an existing repository-relative path from the task tree."})
                    continue
                budget.consume_tools(len(response.message.tool_calls))
                for call, arguments in zip(response.message.tool_calls, checked):
                    if context.is_cancelled():
                        return NodeResult(NodeStatus.CANCELLED)
                    try:
                        async with asyncio.timeout(budget.remaining_seconds()):
                            result = await tool_call(self.events, context, registry, call, arguments, read_refs)
                    except TimeoutError:
                        raise ForgePilotError("llm_budget", "Agent time budget exhausted during tools") from None
                    if not result.success:
                        code = result.error.split(":", 1)[0] if result.error else "tool_error"
                        if call.function.name.startswith("mcp_") and code in {
                                "mcp_unavailable", "mcp_timeout", "mcp_disconnected", "mcp_transient",
                                "mcp_session_expired", "mcp_capacity", "mcp_transport"}:
                            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps({
                                "error_code": code, "available": False,
                                "next_step": "Use the task repository read/search tools for this optional source."})})
                            continue
                        raise ForgePilotError("analysis_tool_failed", code)
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": result.output})
        if stage in _PLAN_STAGES:
            def checked_plan(message):
                if stage == "plan_task":
                    spec, plan = self._task_proposal(context, request, message)
                else:
                    spec, plan = spec_artifact, ExecutionPlan.model_validate_json(message.content)
                # Check path permissions before including a proposed filename in correction feedback.
                self._validate_plan_paths(spec.content, plan)
                return spec, validate_execution_plan(spec.content, plan)

            try:
                spec_artifact, content = checked_plan(response.message)
            except ValueError as exc:
                # JSON Schema cannot express every dependency, Artifact, file
                # scope, or test-policy invariant. One correction is permitted;
                # Repository/permission ForgePilotError denials are not caught.
                if budget.model_calls >= budget.max_model_calls:
                    raise
                if context.is_cancelled():
                    return NodeResult(NodeStatus.CANCELLED)
                reason = (str(exc) if isinstance(exc, ArtifactRelationshipError)
                          else "Check the dependencies, file scope and test policy.")
                regenerate = ("Return the corrected task_spec and execution_plan."
                              if stage == "plan_task" else "Return the corrected ExecutionPlan.")
                messages.append({"role": "user", "content": (
                    f"Plan validation failed. {reason} {regenerate} Use the supplied evidence and preserve task policy.")})
                response = await model_call(self.events, context, definition, client,
                                            messages, [], output_schema=schema)
                if response.message.tool_calls:
                    raise ForgePilotError("policy_denied", "Plan correction cannot request tools")
                spec_artifact, content = checked_plan(response.message)
        else:
            content = STAGES[stage][1].model_validate_json(response.message.content)
        if isinstance(content, TaskSpec):
            validate_task_spec(content)
            if content.data_policy != request.data_policy or content.repository != request.repository:
                raise ForgePilotError("policy_denied", "Model changed trusted task policy")
            self._validate_test_policy(content)
        elif isinstance(content, EvidenceBundle):
            validate_evidence_bundle(content, project_context=project_context)
            try:
                registry.validate_evidence(content, project_context=project_context)
            except ForgePilotError as exc:
                # A syntactically valid bundle can still cite a missing file,
                # stale hash, or invalid line span. Give the Analyst one chance
                # to correct its own citations without relaxing the evidence
                # boundary or granting another tool call.
                if (exc.code not in {"repository_path", "evidence_location", "evidence_stale"}
                        or budget.model_calls >= budget.max_model_calls):
                    raise
                if context.is_cancelled():
                    return NodeResult(NodeStatus.CANCELLED)
                messages.append({"role": "user", "content": (
                    "The EvidenceBundle contains a missing or stale repository evidence location. "
                    "Regenerate the complete EvidenceBundle using only repository files and "
                    "hashes already verified by the read-only tool results. Include exact "
                    "repository-relative paths, line spans, symbols, and full current file hashes. "
                    "Do not request tools or change the task policy.")})
                response = await model_call(self.events, context, definition, client,
                                            messages, [], output_schema=schema)
                if response.message.tool_calls:
                    raise ForgePilotError("policy_denied", "Evidence correction cannot request tools")
                content = EvidenceBundle.model_validate_json(response.message.content)
                validate_evidence_bundle(content, project_context=project_context)
                registry.validate_evidence(content, project_context=project_context)
            self._receipts[key] = registry.external_receipts
        parents = context.input_artifact_ids
        if stage == "plan_task":
            parents = (spec_artifact.artifact_id, *parents)
        artifact = create_artifact(task_id=context.task_id, producer=definition.agent_id,
            producer_node=stage, parent_artifact_ids=parents, content=content)
        with self.events.missions.consistent_view():
            if context.is_cancelled():
                return NodeResult(NodeStatus.CANCELLED)
            if stage == "plan_task":
                self.reviews.publish(spec_artifact, artifact)
                outputs = (spec_artifact, artifact)
            else:
                self.events.artifacts.put(artifact)
                outputs = (artifact,)
        return NodeResult(NodeStatus.SUCCEEDED, output_artifact_ids=tuple(a.artifact_id for a in outputs),
            decision_summary=" and ".join(a.artifact_type for a in outputs) + " validated",
            metrics=NodeMetrics(model_calls=budget.model_calls-before[0], tool_calls=budget.tool_calls-before[1],
                total_tokens=budget.input_tokens+budget.output_tokens-before[2]))

    def _check_data_route(self, definition, policy):
        if policy.cloud_model_allowed:
            return
        route = self.gateway.router.validate_agent(definition)
        if route_uses_cloud(route):
            raise ForgePilotError("policy_denied", "Data policy forbids the configured cloud model route")

    def _retrieval_for(self, policy):
        from ..rag.mission import MissionRetrievalService
        if isinstance(self.retrieval, MissionRetrievalService):
            if self.retrieval.data_policy != policy:
                raise ForgePilotError("policy_denied", "Retrieval differs from frozen task data policy")
            return self.retrieval
        if policy.cloud_model_allowed or self.retrieval is None:
            return self.retrieval
        from ..rag.retrieval import RetrievalService
        # Unknown adapters cannot prove that they do not send task text away.
        # Clone the built-in service without *any* network/vector/refresh path;
        # never mutate shared chat/index services to enforce a task's policy.
        if type(self.retrieval) is not RetrievalService:
            return None
        return RetrievalService(self.retrieval.repository_id, self.repository,
            self.retrieval.config, None, None, code_intelligence=self.intelligence,
            rrf_k=self.retrieval.rrf_k)

    def verify_evidence(self, task_id, bundle):
        receipts = tuple(receipt for (task, _), values in self._receipts.items()
                         if task == task_id for receipt in values)
        validate_evidence(bundle, self.repository, external_receipts=receipts,
                          project_context=self.project_context(task_id))

    def _join(self, context):
        bundles = self._inputs(context, EvidenceBundle)
        expected = {"generalist.v1"} if self.single_agent else {
            "root-cause-analyst.v1", "impact-test-analyst.v1"}
        if len(bundles) != len(expected) or {a.producer for a in bundles} != expected:
            raise NodeExecutionError(FailureKind.MODEL_CONTRACT_VIOLATION, "Expected Analyst artifacts are required")
        items = []
        try:
            for bundle in bundles:
                self.verify_evidence(context.task_id, bundle.content)
                for item in bundle.content.items:
                    items.append(item.model_copy(update={"evidence_id": f"EV-{len(items)+1}"}))
            agents = self._active_agents.get(context.task_id, self.agents)
            if ((not self.single_agent and agents.get("orchestrator.v1").prompt_version != "orchestrator-prompt.v1")
                    or is_bootstrap(self.project_context(context.task_id))):
                summary = "\n\n".join(f"{bundle.producer_node}: {bundle.content.summary}" for bundle in bundles)
            elif self.single_agent:
                summary = "Verified single-Agent analysis evidence joined; original provenance retained in parent artifact."
            else:
                # Replaying a frozen v1 analysis keeps the planner's original input.
                summary = "Root Cause and Impact/Test evidence joined; original provenance retained in parent artifacts."
            merged = EvidenceBundle(items=tuple(items), summary=summary)
            self.verify_evidence(context.task_id, merged)
            artifact = create_artifact(task_id=context.task_id, producer="orchestrator.v1",
                producer_node="join_evidence", parent_artifact_ids=tuple(a.artifact_id for a in bundles), content=merged)
            with self.events.missions.consistent_view():
                if context.is_cancelled():
                    return NodeResult(NodeStatus.CANCELLED)
                self.events.artifacts.put(artifact)
            return NodeResult(NodeStatus.SUCCEEDED, output_artifact_ids=(artifact.artifact_id,),
                              decision_summary=f"Joined {len(bundles)} Analyst artifacts and {len(items)} verified evidence items")
        except ForgePilotError as exc:
            raise NodeExecutionError(FailureKind.REPOSITORY_CONFLICT, exc.code) from None

    def _gate(self, context):
        specs, plans = self._inputs(context, TaskSpec), self._inputs(context, ExecutionPlan)
        if len(specs) != 1 or len(plans) != 1:
            raise NodeExecutionError(FailureKind.MODEL_CONTRACT_VIOLATION, "Incomplete execution review")
        for evidence in self._inputs(context, EvidenceBundle):
            self.verify_evidence(context.task_id, evidence.content)
        self.reviews.bind(context.task_id, specs[0], plans[0])
        return NodeResult(NodeStatus.AWAITING_HUMAN, output_artifact_ids=(specs[0].artifact_id, plans[0].artifact_id),
                          decision_summary="Approve TaskSpec, ExecutionPlan and Scope together")

    def review(self, task_id):
        return self.reviews.get(task_id)

    def _standalone_review_graph(self, task_id):
        graph = read_frozen_graph(self.events.missions.get_graph_run(task_id))
        source = analysis_request_node(graph)
        if source is None or "request" not in source.settings:
            raise ForgePilotError("graph_definition", "Frozen task has no analysis request")
        agents = AgentRegistry.for_analysis(graph, include_generalist=self.single_agent)
        expected = self._graph(agents, _plain_json(source.settings["request"]),
                               legacy=graph.graph_id in LEGACY_ORDINARY_ANALYSIS_IDS,
                               locked_task_spec=_plain_json(source.settings.get("task_spec")),
                               skills=stored_graph_skills(self.events, task_id, graph))
        verify_workflow_graph(graph, expected, "Persisted analysis definition changed")
        self.runner.assert_definition(self.runner.store.snapshot(task_id), validate_graph(graph))
        return graph

    def approve(self, review, *, approved_by="user"):
        with self.events.missions.consistent_view():
            self._load_review_graph(review.task_id)
            self.validate_review_evidence(review.task_id)
            return self.reviews.approve(review, approved_by=approved_by)

    def validate_review_evidence(self, task_id):
        source = analysis_evidence_node(self.runner.store.snapshot(task_id))
        if source is None or source.status is not NodeStatus.SUCCEEDED or len(source.result.output_artifact_ids) != 1:
            raise ForgePilotError("invalid_state", "Analysis evidence is incomplete")
        evidence = self.events.artifacts.get(source.result.output_artifact_ids[0])
        if evidence.task_id != task_id or evidence.producer_node != source.node_id:
            raise ForgePilotError("artifact_scope", "Evidence differs from the reviewed analysis")
        self.verify_evidence(task_id, evidence.content)
        return source.result.output_artifact_ids

    def revise(self, review, *, task_spec, plan):
        """Explicit user revision of the complete package, including scope.

        A revised plan must be supplied with its new TaskSpec; model replanning
        can instead start a fresh analysis run. Evidence is rechecked here.
        """
        spec = validate_task_spec(TaskSpec.model_validate(task_spec))
        evidence_ids = self.validate_review_evidence(review.task_id)
        original = self.events.artifacts.get(review.task_spec_artifact_id)
        # A revision cannot silently introduce new data permissions.
        if spec.data_policy != original.content.data_policy or spec.repository != original.content.repository:
            raise ForgePilotError("policy_denied", "Data policy and repository require a new explicit analysis request")
        revised = create_artifact(task_id=review.task_id, producer=original.producer, producer_node="review_revision",
            parent_artifact_ids=(original.artifact_id,), content=spec)
        plan_data = plan.model_dump(mode="json") if isinstance(plan, ExecutionPlan) else dict(plan)
        plan_data["task_spec_artifact_id"] = revised.artifact_id
        revised_plan = validate_execution_plan(spec, ExecutionPlan.model_validate(plan_data))
        self._validate_plan_paths(spec, revised_plan)
        self._validate_test_policy(spec)
        proposed = create_artifact(task_id=review.task_id, producer=original.producer, producer_node="review_revision",
            parent_artifact_ids=(revised.artifact_id, *evidence_ids, review.plan_artifact_id), content=revised_plan)
        with self.events.missions.consistent_view():
            graph = self._load_review_graph(review.task_id)
            skills = stored_graph_skills(self.events, review.task_id, graph)
            if skills:
                validate_skill_routes(self, skills, spec.data_policy,
                                      combined=analysis_evidence_node(graph).node_id == "analyze_task")
            gate = graph.node("execution_approval")
            return self.reviews.replace(review, revised, proposed, gate, self.runner.policy.definition_hash,
                                        evidence_ids=evidence_ids)

    def _validate_plan_paths(self, spec, plan):
        from fnmatch import fnmatchcase
        from ..integrity import is_test_path
        files = {path for step in plan.steps for path in step.expected_files}
        if not spec.test_policy.allow_new_tests and any(step.adds_tests for step in plan.steps):
            raise ValueError("Plan adds tests forbidden by TaskSpec")
        if len(files) > spec.allowed_scope.max_changed_files:
            raise ValueError("Plan exceeds file budget")
        new_test_paths = set()
        for path in files:
            normalized = self.repository.normalize_plan_path(path)
            if normalized != path:
                raise ValueError("Expected canonical relative file path")
            if (not any(fnmatchcase(path.casefold(), pattern.casefold()) for pattern in spec.allowed_scope.path_patterns)
                    or any(fnmatchcase(path.casefold(), pattern.casefold()) for pattern in spec.forbidden_scope)):
                raise ValueError("Plan file is outside TaskSpec scope")
            if is_test_path(path):
                exists = self.repository.is_file(path, allow_missing=True)
                if exists and spec.test_policy.existing_tests_read_only:
                    raise ValueError("Existing tests require separate explicit approval")
                if not exists:
                    if not spec.test_policy.allow_new_tests:
                        raise ValueError("TaskSpec does not permit new tests")
                    new_test_paths.add(path)
        for step in plan.steps:
            new_tests = sorted(new_test_paths.intersection(step.expected_files))
            if new_tests and not step.adds_tests:
                raise ArtifactRelationshipError(
                    f"{step.step_id} declares adds_tests=false but expected_files includes new test files "
                    f"{new_tests}. Set adds_tests=true on this step to create them.")

    @staticmethod
    def _validate_test_policy(spec, *, allow_locked_test_scope=False):
        policy = spec.test_policy
        if policy.existing_tests_read_only and not policy.modifiable_existing_test_patterns:
            return
        if (allow_locked_test_scope and not policy.existing_tests_read_only
                and policy.modifiable_existing_test_patterns
                and all(not any(char in path for char in "*?[") for path in policy.modifiable_existing_test_patterns)):
            # This only admits exact paths into the frozen specification. The
            # writer and validator still need a separate plan-bound test grant.
            return
        if not policy.existing_tests_read_only or policy.modifiable_existing_test_patterns:
            raise ForgePilotError("policy_denied", "Existing tests require independent user approval")


__all__ = ["AnalysisRequest", "AnalysisService"]
