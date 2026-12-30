import QtQuick
import QtTest
import "../../client/ui/missions/WorkflowUi.js" as Flow

Item {
    id: root
    width: 1200
    height: 800

    QtObject {
        id: delivery
        property bool busy: false
        property bool hasRevisedCandidate: false
        property bool canPreview: true
        property bool canConfirm: false
        property bool candidateValidated: true
        property string previewMode: ""
        property string previewTarget: ""
        property string error: ""
        property string abandonBlockReason: ""
        signal changed()
    }

    TestCase {
        name: "WorkflowViews"
        when: windowShown

        function view(name, properties) {
            const component = Qt.createComponent("../../client/ui/missions/" + name + ".qml")
            const item = createTemporaryObject(component, root, properties)
            verify(item, component.errorString())
            waitForRendering(item)
            return item
        }

        function mission(artifacts) {
            return {
                taskId: "task", revision: 2, synchronized: true, busy: false, status: "succeeded",
                snapshot: {request: "修复退出码"}, recovery: {}, approval: {available: false, error: ""}, delivery: delivery,
                changeReview: {candidateStatus: "original", undoPending: false},
                artifacts: {count: artifacts.length, get: index => artifacts[index]}
            }
        }

        function test_graphLayoutAndExpansion() {
            const records = ["analyze_task", "plan_task", "execution_approval", "baseline_capture", "implementer",
                             "validation_0", "reviewer_0", "delivery_bundle"].map(id => ({nodeId: id, status: "pending"}))
            records[0].status = "running"
            const graph = view("WorkflowGraph", {width: 1100, height: 600, stages: Flow.buildStages(records, [])})
            const expand = findChild(graph, "workflowStageExpand")
            const header = findChild(graph, "workflowStage")
            compare(header.stageId, "analysis")
            verify(!header.expanded)
            compare(header.parent.running, true)
            let selected = ""
            graph.nodeSelected.connect(id => selected = id)
            mouseClick(expand)
            tryCompare(header, "expanded", true)
            waitForRendering(graph)
            const step = findChild(graph, "workflowNode")
            compare(step.nodeId, "analyze_task")
            verify(step.visible)
            mouseClick(step)
            compare(selected, "analyze_task")
            for (const width of [320, 420, 520, 658, 860, 1060, 1200]) {
                graph.width = width
                waitForRendering(graph)
                for (let i = 0; i < 5; ++i) {
                    verify(graph.stageX(i) >= 0 && graph.stageX(i) + graph.tileWidth <= width)
                    if (i >= graph.columns) {
                        const prev = i - graph.columns
                        verify(graph.stageY(i) >= graph.stageY(prev) + graph.stageHeight(prev))
                    }
                }
            }
            mouseClick(expand)
            tryCompare(header, "expanded", false)
        }

        function test_skillTopicsKeepStoredValues() {
            const topics = ["root_cause_analysis", "impact_test_analysis"]
            const draft = {name: "定位问题", content: {stages: [topics[0]]}}
            const editor = view("SkillDraftEditor", {width: 600, draft: draft, selectableStages: topics})
            editor.load(draft)
            const cause = findChild(editor, "skillDraftRootStage")
            const impact = findChild(editor, "skillDraftImpactStage")
            compare(cause.text, "问题根因")
            compare(impact.text, "影响范围与测试")
            verify(cause.checked && !impact.checked)
            impact.click()
            compare(editor.edits.content.stages, [topics[1], topics[0]])
            compare(Flow.nodeTitle({node_id: "analyze_task"}), "综合项目分析")
        }

        function test_approval() {
            const task = mission([
                {artifactId: "spec", contentHash: "a", content: {objective: "修复退出码",
                    allowed_scope: {path_patterns: ["src/*"], max_changed_files: 1},
                    acceptance_criteria: [{description: "程序返回零", verification: "ctest"}]}},
                {artifactId: "plan", contentHash: "b", content: {summary: "修正入口", steps: [
                    {action: "调整返回值", expected_files: ["src/main.cpp"], verification: ["ctest"], risk: "低"}]}}
            ])
            task.status = "awaiting_human"
            const review = {task_id: task.taskId, revision: 2, review_hash: "hash", task_spec_artifact_id: "spec",
                            plan_artifact_id: "plan", task_spec_hash: "a", plan_hash: "b"}
            let approved = null
            task.approval = {review: review, available: true, error: "",
                             decideExecution: (id, item, decision) => approved = [id, item.revision, decision]}
            const panel = view("ApprovalPanel", {mission: task, width: 400})
            const details = findChild(panel, "missionApprovalDetails").text
            for (const value of ["修复退出码", "src/*", "调整返回值", "src/main.cpp", "程序返回零", "CTest 测试"])
                verify(details.includes(value), value)
            const approve = findChild(panel, "missionApproveButton")
            verify(approve.visible && approve.enabled)
            approve.click()
            compare(approved, ["task", 2, true])
        }

        function test_baselineAndReports() {
            const task = mission([])
            task.status = "retryable"
            task.buildRepair = {record: {task_id: "task", status: "available"}, busy: false, error: "", refresh: () => {}}
            let retried = ""
            task.retry = id => retried = id
            const baseline = {nodeId: "baseline_capture", attempt: 1, status: "retryable", actions: ["retry"],
                              result: {decision_summary: "预设文件无效", error_summary: "preset_invalid"}}
            const details = view("WorkflowDetails", {width: 440, height: 700, mission: task, node: baseline})
            verify(findChild(details, "workflowNodeError").value.includes("预设文件无效"))
            verify(findChild(details, "workflowBuildRepairPanel").visible)
            verify(findChild(details, "buildRepair_propose").enabled)
            findChild(details, "workflowRetryNode").click()
            compare(retried, "baseline_capture")
            details.node = {nodeId: "repair_1", status: "succeeded", attempt: 2,
                            metrics: {duration_ms: 90, model_calls: 1, tool_calls: 3, total_tokens: 175}}
            let changes = []
            details.openChanges.connect((id, attempt) => changes = [id, attempt])
            findChild(details, "workflowNodeOpenChanges").click()
            compare(changes, ["repair_1", 2])
            const more = findChild(details, "workflowNodeMore").text
            for (const text of ["耗时：90 ms", "模型调用：1", "工具调用：3", "Token：175"]) verify(more.includes(text))
            const report = {artifactType: "ValidationReport", content: {status: "failed", tests_passed: 5, tests_failed: 1,
                            commands: [{kind: "build", exit_code: 0}]}}
            verify(details.sections(report)[0].value.includes("构建通过 · 测试通过 5 项，失败 1 项"))
            details.mission = Object.assign({}, task, {status: "awaiting_human"})
            details.node = {nodeId: "reviewer_1", status: "awaiting_human", attempt: 1}
            verify(details.plainPause)
            verify(!findChild(details, "workflowPauseGuidance").visible)
            verify(!findChild(details, "approvalPanel").visible)
            const review = {artifactType: "ReviewReport", content: {verdict: "request_changes",
                            acceptance_criteria: [{criterion_id: "AC-3", status: "not_verified", evidence: "缺少记录"}]}}
            verify(details.sections(review)[1].value.includes("未验证"))
        }

        function test_retryDetails() {
            const metrics = {duration_ms: 1234, model_calls: 4, tool_calls: 3, total_tokens: 175}
            const previous = {status: "retryable", error_summary: "old-error", decision_summary: "old-summary", metrics: metrics}
            const details = view("WorkflowDetails", {width: 440, height: 700, mission: mission([])})
            for (const status of ["ready", "running", "interrupted"]) {
                details.node = {nodeId: "analyze_task", attempt: 2, status: status, result: previous, metrics: metrics}
                const more = findChild(details, "workflowNodeMore").text
                verify(!more.includes("old-summary") && !more.includes("old-error"))
                verify(!more.includes("1234 ms") && !more.includes("模型调用：4"))
                verify(!findChild(details, "workflowNodeError").visible)
            }
        }

        function test_deliveryReferences() {
            const task = mission([
                {artifactId: "writer", artifactType: "ChangeSet", content: {summary: "修复退出码"}},
                {artifactId: "diff", artifactType: "ChangeSet", producer: "workspace.v1",
                 parentArtifactIds: ["writer"], content: {files: [{change_type: "modified", path: "main.cpp"}]}},
                {artifactId: "test", artifactType: "ValidationReport", content: {tests_passed: 7, tests_failed: 0,
                    commands: [{kind: "build", exit_code: 0}]}},
                {artifactId: "bundle", artifactType: "DeliveryBundle", content: {change_set_artifact_id: "diff",
                    validation_report_artifact_id: "test", reviewer_conclusion: "验证通过", changed_files: ["main.cpp"]}},
                {artifactId: "later", artifactType: "ChangeSet", content: {summary: "其他修订"}}
            ])
            const panel = view("DeliveryPanel", {mission: task, width: 400})
            compare(panel.changeSummary, "修复退出码")
            verify(panel.validationSummary.includes("测试通过 7 项"))
            verify(panel.bundleDetails.includes("修改文件 1 个"))
            verify(panel.bundleDetails.includes("独立审查：验证通过"))
            panel.mission = Object.assign({}, task, {changeReview: {candidateStatus: "ready", bundleId: "bundle"}})
            compare(panel.changeSummary, "修改 main.cpp")
        }
    }
}
