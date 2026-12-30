import QtQuick
import QtTest
import "../../client/ui/missions/WorkflowUi.js" as Flow

TestCase {
    name: "WorkflowUi"

    function node(id, status = "pending", route = null) {
        return {nodeId: id, status: status, attempt: ["pending", "ready", "skipped"].includes(status) ? 0 : 1,
                result: route ? {next_route: route} : null}
    }

    function graph() {
        const ids = ["analyze_task", "plan_task", "execution_approval", "baseline_capture", "implementer",
                     "validation_0", "reviewer_0"]
        for (let round = 1; round <= 3; ++round)
            ids.push("repair_" + round, "validation_" + round, "reviewer_" + round)
        return ids.concat("delivery_bundle").map(id => node(id))
    }

    function steps(stage) { return stage.nodes.map(Flow.idOf) }

    function test_newTask() {
        const records = graph()
        records[0] = node("analyze_task", "running")
        const stages = Flow.buildStages(records, [])
        compare(stages.map(stage => stage.title), ["分析与规划", "方案审批", "代码实现", "验证与审查", "成果交付"])
        compare(stages.map(stage => stage.status), ["running", "pending", "pending", "pending", "pending"])
        compare(steps(stages[0]), ["analyze_task", "plan_task"])
        compare(stages[0].nodes.map(Flow.nodeTitle), ["综合项目分析", "生成执行方案"])
        compare(steps(stages[2]), ["baseline_capture", "implementer"])
        compare(steps(stages[3]), ["validation_0", "reviewer_0"])
        compare(records.length, 17)
    }

    function test_history() {
        for (const ids of [["draft_task_spec", "analyst_fanout", "root_cause_analysis", "impact_test_analysis",
                            "join_evidence", "generate_plan"],
                           ["draft_task_spec", "generalist_analysis", "join_evidence", "generalist_plan"]]) {
            const records = ids.map(id => ({node_id: id, status: "succeeded", attempt: 1}))
            const stages = Flow.buildStages(records.concat(graph().slice(2)), [])
            compare(stages.length, 5)
            compare(steps(stages[0]), ids)
            compare(stages[0].status, "succeeded")
            for (const record of records) verify(!Flow.nodeTitle(record).includes("_"))
        }
    }

    function test_historyCompletedWithRepair() {
        const validation = node("validation_0", "completed", "repair")
        compare(Flow.visualStatus(validation, []).status, "needs_repair")
        const report = {producer_node: "validation_0", artifact_type: "ValidationReport", content: {status: "failed"}}
        validation.result = null
        compare(Flow.visualStatus(validation, [report]).status, "needs_repair")
    }

    function test_historyParallelFailure() {
        const records = [node("root_cause_analysis", "retryable"), node("impact_test_analysis", "failed")]
        const stage = Flow.buildStages(records, [])[0]
        compare(stage.currentNodeId, "impact_test_analysis")
        compare(stage.status, "failed")
        records[0].status = "interrupted"
        compare(Flow.buildStages(records, [])[0].status, "interrupted")
    }

    function test_success() {
        const records = graph()
        for (const i of [0, 1, 2, 3, 4, 5, 6, 16]) records[i] = node(records[i].nodeId, "succeeded")
        records[5].result = {next_route: "review"}
        records[6].result = {next_route: "deliver"}
        for (const state of ["pending", "skipped"]) {
            for (let i = 7; i < 16; ++i) records[i].status = state
            const stages = Flow.buildStages(records, [])
            compare(steps(stages[3]), ["validation_0", "reviewer_0"])
            compare(stages.filter(stage => stage.status === "succeeded").length, 5)
            compare(Flow.currentRecord(Flow.visibleNodes(records)).nodeId, "delivery_bundle")
        }
    }

    function test_repairs() {
        const records = graph()
        records[5] = node("validation_0", "succeeded", "repair")
        records[6] = node("reviewer_0", "skipped")
        records[7] = node("repair_1", "ready")
        let stage = Flow.buildStages(records, [])[3]
        compare(steps(stage), ["validation_0", "repair_1", "validation_1", "reviewer_1"])
        compare(stage.currentNodeId, "repair_1")
        compare(Flow.visualStatus(records[5], []).status, "needs_repair")
        records[7] = node("repair_1", "succeeded")
        records[8] = node("validation_1", "succeeded", "review")
        records[9] = node("reviewer_1", "succeeded", "repair")
        records[10] = node("repair_2", "running")
        stage = Flow.buildStages(records, [])[3]
        compare(stage.status, "running")
        compare(steps(stage).slice(4), ["repair_2", "validation_2", "reviewer_2"])
        records[10] = node("repair_2", "succeeded")
        records[11] = node("validation_2", "succeeded", "review")
        records[12] = node("reviewer_2", "succeeded", "deliver")
        stage = Flow.buildStages(records, [])[3]
        compare(stage.currentNodeId, "reviewer_2")
        compare(stage.status, "succeeded")
        compare(stage.nodes.length, 7)
    }

    function test_pauses() {
        const records = graph()
        records[2] = node("execution_approval", "awaiting_human")
        records[2].pendingAction = "execution"
        compare(Flow.buildStages(records, [])[1].label, "等待审批")
        records[2].pendingAction = ""
        compare(Flow.buildStages(records, [])[1].label, "等待处理")
        records[2].actions = ["resume"]
        compare(Flow.buildStages(records, [])[1].label, "等待恢复")
        records[2] = node("execution_approval", "succeeded")
        records[6] = node("reviewer_0", "awaiting_human")
        records[6].result = {decision_summary: "缺少 AC-3 的人工验收记录。"}
        const stage = Flow.buildStages(records, [])[3]
        compare(stage.label, "等待人工验证")
        compare(stage.status, "awaiting_human")
        compare(stage.nodes.length, 2)
        compare(Flow.currentRecord(Flow.visibleNodes(records)).nodeId, "reviewer_0")
        verify(!Flow.visualStatus(records[6], []).needsRepair)
    }

    function test_retryDoesNotReusePreviousReport() {
        const validation = node("validation_0", "running")
        validation.result = {status: "retryable", output_artifact_ids: ["old"]}
        const reports = [{artifactId: "old", producerNode: "validation_0", artifactType: "ValidationReport"}]
        compare(Flow.artifactsForNode(reports, validation), [])
        validation.status = "succeeded"
        validation.result = {status: "succeeded", next_route: "review", output_artifact_ids: ["new"]}
        compare(Flow.artifactsForNode(reports, validation), [])
        reports.push({artifactId: "new", producerNode: "validation_0", artifactType: "ValidationReport"})
        compare(Flow.artifactsForNode(reports, validation).map(Flow.artifactId), ["new"])
    }

    function test_scopeProposalFollowsRevisionAndAttempt() {
        const repair = node("repair_1", "awaiting_human")
        repair.pendingAction = "scope_expansion"
        const proposal = {node_id: "repair_1", task_id: "task", revision: 3, attempt: 1, status: "pending"}
        const mission = {taskId: "task", status: "awaiting_human", revision: 3, approval: {scopeExpansion: proposal}}
        compare(Flow.scopeProposal(mission, repair), proposal)
        compare(Flow.buildStages([repair], [])[3].label, "扩围待审批")
        mission.revision = 4
        compare(Flow.scopeProposal(mission, repair), {})
        proposal.revision = 4
        repair.attempt = 2
        compare(Flow.scopeProposal(mission, repair), {})
    }

    function test_retryWithoutNewReport() {
        const validation = node("validation_0", "failed")
        validation.attempt = 2
        validation.result = {status: "failed", output_artifact_ids: []}
        const reports = [{artifactId: "old", producerNode: "validation_0", artifactType: "ValidationReport"}]
        compare(Flow.artifactsForNode(reports, validation), [])
        validation.status = "interrupted"
        validation.result = {status: "retryable", output_artifact_ids: ["old"]}
        compare(Flow.artifactsForNode(reports, validation), [])
    }

    function test_baselineRetryAndCancel() {
        const records = graph()
        for (const state of ["failed", "retryable", "interrupted", "ready", "running"]) {
            records[3] = node("baseline_capture", state)
            records[3].result = {status: "retryable", error_summary: "preset_invalid"}
            const stage = Flow.buildStages(records, [])[2]
            compare(stage.currentNodeId, "baseline_capture")
            compare(stage.status, state)
        }
        for (let i = 0; i < records.length; ++i) {
            if (i < 4) records[i] = node(records[i].nodeId, "succeeded")
            else records[i].status = "cancelled"
        }
        const stages = Flow.buildStages(records, [])
        compare(stages.filter(stage => stage.status === "succeeded").length, 2)
        compare(stages[2].status, "cancelled")
        compare(Flow.currentRecord(Flow.visibleNodes(records)).nodeId, "implementer")
        verify(steps(stages[3]).every(id => id.endsWith("_0")))
    }
}
