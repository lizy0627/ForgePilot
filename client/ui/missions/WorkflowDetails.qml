pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme
import "../components/Ui.js" as Ui
import "WorkbenchUi.js" as W
import "WorkflowUi.js" as Flow

Item {
    id: root
    objectName: "workflowDetails"
    required property var mission
    property var node: ({})
    property var artifacts: []
    property bool compact: false
    property bool recoveryAvailable: false
    readonly property var recoveryPlan: {
        var plan = mission.recovery
        return recoveryAvailable && plan.task_id === mission.taskId && plan.revision === mission.revision ? plan : ({})
    }
    readonly property string nodeId: node.nodeId || node.node_id || ""
    readonly property var result: node.result || ({})
    readonly property var visual: Flow.visualStatus(node, artifacts)
    readonly property string status: visual.status
    readonly property bool approvalNode: node.pendingAction === "execution"
        || (node.status !== "awaiting_human" && nodeId === "execution_approval")
    readonly property bool deliveryNode: nodeId === "delivery_bundle" || node.nodeType === "delivery"
    readonly property bool historicalDelivery: deliveryNode && node.attempt > 0 && mission.delivery.hasRevisedCandidate
        && !!artifactContent("DeliveryBundle").change_set_artifact_id
    readonly property var candidateReports: deliveryNode && mission.changeReview.candidateStatus === "ready"
        ? [delivery.bundle.validation_report_artifact_id, delivery.bundle.review_report_artifact_id]
              .map(id => W.artifactById(mission.artifacts, id)).filter(item => !!item.artifactId)
        : []
    readonly property var revisionReports: {
        if (!deliveryNode || !mission.delivery.hasRevisedCandidate) return []
        // Failed checks may not have a bundle. Keep them available as records
        // without treating the most recent report as an approved result.
        const nodes = new Set(Flow.nodes(mission.graph).map(Flow.idOf))
        const current = new Set(candidateReports.map(Flow.artifactId))
        return Flow.list(mission.artifacts).filter(item =>
            ["ValidationReport", "ReviewReport"].includes(item.artifactType)
            && !nodes.has(item.producerNode) && !current.has(item.artifactId)).reverse()
    }
    readonly property var selectedReport: reportToggle.checked ? revisionReports[reportChoice.currentIndex] : null
    readonly property bool writerNode: nodeId === "implementer" || /^repair_\d+$/.test(nodeId)
    readonly property bool pausedNode: !mission.delivery.hasRevisedCandidate && mission.status === "awaiting_human" && node.status === "awaiting_human"
        && !approvalNode && node.nodeType !== "human_gate"
    readonly property bool plainPause: pausedNode && !scopePanel.structured
    signal closeRequested()
    signal openChanges(string nodeId, int attempt)
    signal cancelRequested()
    implicitWidth: 420
    implicitHeight: 640

    function focusHeader() { closeButton.forceActiveFocus(Qt.OtherFocusReason) }

    function hasAction(action) { return (node.actions || []).indexOf(action) >= 0 }
    function text(value) {
        if (value === undefined || value === null || value === "") return "—";
        return String(value);
    }
    function list(values) { return values && values.length ? values.map(function(value) { return root.text(value) }).join("\n") : "无" }
    function flag(value) { return value ? "是" : "否" }
    function artifactType(artifact) { return artifact.artifactType || artifact.artifact_type || "" }
    function artifactContent(type) {
        for (var i = 0; i < artifacts.length; ++i)
            if (artifactType(artifacts[i]) === type) return artifacts[i].content || {};
        return {};
    }
    function knownArtifactTitle(type) {
        var titles = {TaskSpec:"任务说明", EvidenceBundle:"分析证据", ExecutionPlan:"执行计划", ChangeSet:"代码修改",
            ValidationReport:"构建与测试", ReviewReport:"独立审查", DeliveryBundle:"交付结果"};
        return titles.hasOwnProperty(type) ? titles[type] : "";
    }
    function reportLabel(data) {
        if (data.status) return Ui.status(data.status)
        return ({approve: "通过", request_changes: "要求修改", reject: "拒绝"})[data.verdict] || "—"
    }
    function sections(artifact) {
        var data = artifact.content || {}, entries = [];
        function add(title, value) { if (value) entries.push({title:title, value:String(value)}) }
        switch (artifactType(artifact)) {
        case "TaskSpec":
            add("目标", (data.title || "") + "\n" + (data.objective || ""));
            var problem = data.problem || {};
            add("问题与预期", "当前行为：" + text(problem.observed_behavior) + "\n预期行为：" + text(problem.expected_behavior)
                + "\n复现步骤：\n" + list(problem.reproduction_steps));
            add("验收标准", (data.acceptance_criteria || []).map(function(item) {
                return item.id + " · " + item.description + "\n验证方式：" + item.verification;
            }).join("\n\n"));
            var scope = data.allowed_scope || {}, policy = data.test_policy || {}, privacy = data.data_policy || {};
            add("修改范围与约束", "允许范围：\n" + list(scope.path_patterns) + "\n最多修改：" + text(scope.max_changed_files)
                + " 个文件\n禁止范围：\n" + list(data.forbidden_scope) + "\n既有测试只读：" + flag(policy.existing_tests_read_only)
                + "\n允许新增测试：" + flag(policy.allow_new_tests) + "\n允许修改的既有测试：\n" + list(policy.modifiable_existing_test_patterns)
                + "\n允许云端模型：" + flag(privacy.cloud_model_allowed) + "\n允许外部工具：" + flag(privacy.external_mcp_allowed));
            add("假设与风险", "风险级别：" + text(data.risk_level) + "\n假设：\n" + list(data.assumptions) + "\n风险：\n" + list(data.risks));
            break;
        case "EvidenceBundle":
            if (data.items && !data.items.length) add("证据状态", W.emptyEvidenceText(root.mission.snapshot));
            add("分析结论", data.summary);
            break;
        case "ExecutionPlan":
            add("计划摘要", data.summary);
            add("执行步骤", (data.steps || []).map(function(step) {
                return step.step_id + " · " + step.action + "\n负责：" + step.owner + "\n依赖：" + list(step.depends_on)
                    + "\n预计文件：\n" + list(step.expected_files) + "\n验证：" + list(step.verification)
                    + "\n对应验收：" + list(step.acceptance_criteria_ids) + "\n新增测试：" + flag(step.adds_tests) + "\n风险：" + step.risk;
            }).join("\n\n"));
            break;
        case "ChangeSet":
            add("修改摘要", data.summary);
            if (data.requires_additional_approval) add("范围变化", "这是该次执行暂停时保存的部分改动。");
            break;
        case "ValidationReport":
            add("验证结论", text(data.summary) + "\n结果：" + reportLabel(data) + "\n测试通过：" + (data.tests_passed || 0)
                + " · 失败：" + (data.tests_failed || 0) + "\n受保护测试：" + text(data.hidden_oracle)
                + "\n测试完整性：" + text(data.test_integrity) + "\n工作区完整性：" + text(data.workspace_integrity)
                + "\n修改范围：" + text(data.diff_scope) + "\n失败分类：" + text(data.failure_classification));
            if ((data.compile_errors || []).length) add("编译错误", list(data.compile_errors));
            break;
        case "ReviewReport":
            add("审查结论", text(data.summary) + "\n结论：" + reportLabel(data) + "\n建议交付：" + flag(data.recommend_delivery));
            add("验收核对", (data.acceptance_criteria || []).map(function(item) {
                return item.criterion_id + " · " + item.status + "\n" + item.evidence;
            }).join("\n\n"));
            if ((data.blocking_issues || []).length) add("阻塞问题", data.blocking_issues.map(function(issue) {
                return issue.issue_id + " · " + issue.description + (issue.path ? "\n路径：" + issue.path : "");
            }).join("\n\n"));
            if ((data.non_blocking_suggestions || []).length) add("改进建议", list(data.non_blocking_suggestions));
            add("测试审查", data.test_review);
            add("安全审查", data.security_review);
            break;
        case "DeliveryBundle":
            add("交付内容", "验证：" + text(data.build_test_summary) + "\n审查：" + text(data.reviewer_conclusion)
                + "\n修改文件：\n" + list(data.changed_files) + "\n补丁路径：" + text(data.patch_path)
                + "\n残余风险：\n" + list(data.risks) + "\n回退：" + text(data.rollback));
            add("使用说明", data.usage_instructions);
            break;
        }
        return entries;
    }

    onNodeIdChanged: {
        if (reportToggle) reportToggle.checked = false
        if (detailsScroll && detailsScroll.contentItem) detailsScroll.contentItem.contentY = 0;
    }

    component ReadableBlock: ColumnLayout {
        id: block
        property string heading: ""
        property string value: ""
        property bool monospace: false
        property int maximumHeight: 220
        spacing: Theme.spaceXs
        RowLayout {
            Layout.fillWidth: true
            Label { text: block.heading; Layout.fillWidth: true; Layout.minimumWidth: 0; wrapMode: Text.WrapAnywhere; color: Theme.secondary; font.weight: Font.DemiBold; textFormat: Text.PlainText }
            Controls.ActionButton {
                text: "复制"; flat: true; icon.source: Theme.icon("copy"); enabled: !!block.value
                Accessible.name: "复制" + block.heading
                onClicked: { readableText.selectAll(); readableText.copy(); readableText.deselect() }
            }
        }
        Controls.AppScrollView {
            id: textScroll
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(block.maximumHeight, Math.max(36, readableText.implicitHeight))
            clip: true; contentWidth: availableWidth
            Controls.AppTextArea {
                id: readableText
                objectName: "workflowReadableText"
                width: textScroll.availableWidth
                text: block.value; readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText
                wrapMode: TextEdit.WrapAnywhere; font.family: block.monospace ? Theme.fontMono : Theme.fontFamily
                font.pixelSize: Theme.fontSizeMd
                leftPadding: block.monospace ? Theme.spaceMd : Theme.spaceXs
                rightPadding: leftPadding
                background: Rectangle {
                    radius: Theme.radiusSm
                    color: block.monospace ? Theme.input : Theme.transparent
                    border.width: readableText.activeFocus ? 2 : 1
                    border.color: readableText.activeFocus ? Theme.focusRing : readableText.hovered ? Theme.controlEdge : Theme.transparent
                }
                Accessible.name: block.heading
            }
        }
    }

    component PagedText: ColumnLayout {
        id: paged
        property string value: ""
        property string heading: "输出"
        property int offset: 0
        readonly property int pageSize: 12000
        onValueChanged: offset = 0
        spacing: Theme.spaceXs
        Label { text: paged.heading; color: Theme.secondary; font.weight: Font.DemiBold; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText }
        Controls.AppScrollView {
            id: outputScroll
            Layout.fillWidth: true; Layout.preferredHeight: 280; clip: true
            Controls.AppTextArea {
                id: pagedOutput; objectName: "workflowPagedOutput"
                text: paged.value.substring(paged.offset, paged.offset + paged.pageSize)
                readOnly: true; selectByMouse: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.NoWrap
                font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeSm
                Accessible.name: paged.heading
            }
        }
        Label {
            Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; color: Theme.muted; font.pixelSize: Theme.fontSizeSm
            text: paged.value.length ? "显示 " + (paged.offset + 1) + "–" + Math.min(paged.value.length, paged.offset + paged.pageSize) + " / " + paged.value.length + " 字符" : "无输出"
        }
        RowLayout {
            Layout.fillWidth: true; spacing: Theme.spaceXs
            Controls.ActionButton { text: "上一段"; enabled: paged.offset > 0; onClicked: paged.offset = Math.max(0, paged.offset - paged.pageSize) }
            Controls.ActionButton { objectName: "workflowCopyOutput"; text: "复制本段"; enabled: !!paged.value; onClicked: { pagedOutput.selectAll(); pagedOutput.copy(); pagedOutput.deselect() } }
            Controls.ActionButton { objectName: "workflowNextOutput"; text: "下一段"; enabled: paged.offset + paged.pageSize < paged.value.length; onClicked: paged.offset += paged.pageSize }
        }
    }

    component ScopeDecisionButton: Controls.ActionButton {
        required property bool approve
        required property var proposal
        property var pressedProposal: null
        // A refresh between press and release must not authorize a different revision.
        onPressed: pressedProposal = Object.assign({}, proposal)
        onCanceled: pressedProposal = null
        onClicked: {
            var reviewed = pressedProposal || proposal
            pressedProposal = null
            root.mission.approval.decideScopeExpansion(reviewed, approve)
        }
    }
    component BuildRepairButton: Controls.ActionButton {
        required property string operation
        required property var proposal
        property var pressedProposal: null
        onPressed: pressedProposal = Object.assign({}, proposal)
        onCanceled: pressedProposal = null
        onClicked: {
            var reviewed = pressedProposal || proposal
            pressedProposal = null
            root.mission.buildRepair.act(operation, reviewed)
        }
    }

    Rectangle { anchors.fill: parent; color: Theme.panel }
    ColumnLayout {
        anchors.fill: parent; anchors.margins: Theme.spaceLg; spacing: Theme.spaceMd
        RowLayout {
            Layout.fillWidth: true
            Label {
                objectName: "workflowDetailsTitle"
                text: root.nodeId ? Flow.nodeTitle(root.node) : "节点详情"
                color: Theme.text; font.pixelSize: Theme.fontSizeLg; font.weight: Font.DemiBold
                textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere; Layout.fillWidth: true; Layout.minimumWidth: 0
            }
            Controls.ActionButton { id: closeButton; objectName: "workflowDetailsClose"; text: root.compact ? "返回流程图" : "关闭"; flat: true; Accessible.name: "关闭节点详情，返回流程图"; onClicked: root.closeRequested() }
        }
        Controls.AppScrollView {
            id: detailsScroll
            objectName: "workflowDetailsScroll"
            Layout.fillWidth: true; Layout.fillHeight: true; Layout.minimumHeight: 0
            clip: true; contentWidth: availableWidth
            ColumnLayout {
                width: detailsScroll.availableWidth; spacing: Theme.spaceMd
                Label {
                    visible: !!root.nodeId
                    text: (root.mission.delivery.hasRevisedCandidate ? "原执行记录 · " : "") + root.visual.label
                        + (root.node.status === "awaiting_human" && !root.mission.delivery.hasRevisedCandidate
                           ? " · 等待你处理" : root.node.agentId ? " · " + root.node.agentId : "")
                        + (root.node.attempt ? " · 第 " + root.node.attempt + " 次尝试" : " · 尚未执行")
                    color: root.visual.needsRepair ? Theme.warning : W.color(root.status); font.weight: Font.DemiBold
                    Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                }
                ReadableBlock {
                    Layout.fillWidth: true; visible: !!root.nodeId
                    heading: root.pausedNode ? "暂停原因" : root.result.decision_summary ? "节点摘要" : "节点职责"
                    value: root.pausedNode ? Flow.pauseReason(root.node)
                        : root.visual.needsRepair ? root.visual.description + (root.result.decision_summary ? "\n" + root.result.decision_summary : "")
                        : root.result.decision_summary || Flow.nodeDescription(root.node)
                    maximumHeight: 150
                }
                Controls.ActionButton {
                    objectName: "workflowNodeOpenChanges"
                    visible: root.writerNode || root.deliveryNode
                    enabled: root.deliveryNode || (root.node.attempt > 0 && root.node.status !== "ready")
                    text: root.deliveryNode ? "查看任务累计代码变更" : "查看本轮代码变更"
                    icon.source: Theme.icon("document")
                    onClicked: root.openChanges(root.deliveryNode ? "" : root.nodeId, root.deliveryNode ? 0 : root.node.attempt)
                }
                Label {
                    objectName: "workflowPauseGuidance"; visible: root.plainPause
                    Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText; color: Theme.secondary
                    text: "此节点没有可审批的文件扩围申请。可查看节点记录" + (root.recoveryAvailable ? "、检查恢复方案" : "") + "或取消任务。"
                }
                ReadableBlock {
                    objectName: "workflowNodeError"
                    Layout.fillWidth: true; visible: !!root.result.error_summary
                    heading: "执行问题"; value: W.nodeFailure(root.result)
                }
                Controls.Panel {
                    id: buildRepairPanel
                    objectName: "workflowBuildRepairPanel"
                    Layout.fillWidth: true
                    visible: root.nodeId === "baseline_capture" && ["failed","retryable"].includes(root.node.status)
                        && !W.isBootstrap(root.mission.snapshot)
                    title: "修复构建配置"
                    readonly property var client: root.mission.buildRepair
                    readonly property var proposal: client && client.record.task_id === root.mission.taskId ? client.record : ({})
                    readonly property string repairStatus: proposal.status || ""
                    readonly property var evidence: proposal.evidence || ({})
                    readonly property var command: evidence.command || ({})
                    readonly property var protection: evidence.test_protection || ({})
                    readonly property var verification: proposal.result || ({})
                    readonly property bool active: visible && !!client && root.mission.synchronized
                    readonly property bool canAct: active && !root.mission.busy && !client.busy
                    onActiveChanged: if (active) Qt.callLater(function() {
                        if (buildRepairPanel.active) buildRepairPanel.client.refresh()
                    })
                    Timer {
                        interval: 2000; repeat: true
                        running: buildRepairPanel.active && buildRepairPanel.repairStatus === "running"
                        onTriggered: buildRepairPanel.client.refresh()
                    }
                    Label {
                        Layout.fillWidth: true; color: Theme.secondary; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                        text: (buildRepairPanel.client && buildRepairPanel.client.error)
                            || ({available:"可为这次基线失败生成修复方案。", pending:"请核对本次允许修改的文件、补丁和验证步骤。",
                                running:"正在隔离工作区修复并验证构建配置。", interrupted:"修复执行已中断，可以从已记录的状态恢复。",
                                failed:"修复验证失败。", rejected:"修复方案已拒绝。", verified:"修复已验证，可从新基线继续原任务。",
                                continued:"已从修复后的基线继续原任务。", unavailable:"当前基线没有可用的构建配置修复方案。"
                               })[buildRepairPanel.repairStatus] || "正在读取基线失败记录…"
                    }
                    ReadableBlock {
                        objectName: "workflowBuildFailureEvidence"
                        visible: !!buildRepairPanel.evidence.summary; Layout.fillWidth: true; heading: "修复前的失败证据"
                        value: root.text(buildRepairPanel.evidence.summary) + "\n源码目录：" + root.text(buildRepairPanel.evidence.cmake_source_dir)
                            + "\n工具链：" + root.text(buildRepairPanel.evidence.toolchain_profile)
                            + "\n失败阶段：" + root.text(buildRepairPanel.evidence.phase)
                    }
                    Controls.LongText {
                        objectName: "workflowBuildFailureCommand"; visible: !!buildRepairPanel.proposal.evidence
                        Layout.fillWidth: true; title: "原始命令与日志"
                        text: (buildRepairPanel.command.executed
                            ? "命令：" + JSON.stringify([buildRepairPanel.command.executable].concat(buildRepairPanel.command.args || []))
                            : "操作：" + root.text(buildRepairPanel.command.phase || buildRepairPanel.evidence.phase))
                            + "\n工作目录：" + root.text(buildRepairPanel.command.cwd)
                            + "\n退出码：" + root.text(buildRepairPanel.command.exit_code)
                            + "\n日志 ID：" + root.text(buildRepairPanel.command.log_artifact_id)
                            + (buildRepairPanel.command.stdout !== undefined || buildRepairPanel.command.stderr !== undefined
                                ? "\n\n标准输出\n" + (buildRepairPanel.command.stdout || "（空）")
                                    + "\n\n标准错误\n" + (buildRepairPanel.command.stderr || "（空）")
                                : "\n\n" + (buildRepairPanel.command.output_summary || ""))
                    }
                    ReadableBlock {
                        objectName: "workflowBuildRepairTestProtection"
                        visible: !!buildRepairPanel.proposal.evidence; Layout.fillWidth: true; heading: "修复前的测试保护"
                        value: {
                            var protection = buildRepairPanel.protection
                            var lines = ["修前 CTest 清单不可取得。", protection.static_names
                                ? "静态登记：" + protection.static_names.length + " 项测试" : "尚未采集静态测试登记。"]
                            var count = "（" + (protection.trusted_names || []).length + " 项测试）"
                            if (protection.trusted_source === "independent_acceptance")
                                lines.push("独立验收清单" + count)
                            else if (protection.trusted_source)
                                lines.push("可信历史任务：" + protection.trusted_source + count)
                            else
                                lines.push("缺少可信的修前清单依据。")
                            if (protection.reference_sha256) lines.push("清单 SHA-256：" + protection.reference_sha256)
                            return lines.join("\n")
                        }
                    }
                    Controls.LongText {
                        visible: !!buildRepairPanel.proposal.evidence; Layout.fillWidth: true; title: "构建选择、文件哈希与测试保护"
                        text: JSON.stringify({build_config:buildRepairPanel.evidence.build_config, selection:buildRepairPanel.evidence.selection,
                            relevant_file_hashes:buildRepairPanel.evidence.relevant_file_hashes,
                            test_protection:buildRepairPanel.evidence.test_protection}, null, 2)
                    }
                    ReadableBlock {
                        objectName: "workflowBuildRepairApproval"
                        Layout.fillWidth: true; visible: !!buildRepairPanel.proposal.plan_hash; heading: "修复审批范围"
                        value: "允许修改的文件\n" + root.list(buildRepairPanel.proposal.allowed_files)
                            + "\n\n验证步骤\n" + root.list(buildRepairPanel.proposal.validation_steps)
                    }
                    Controls.LongText {
                        visible: !!buildRepairPanel.proposal.patch; Layout.fillWidth: true
                        title: "修复补丁"; text: buildRepairPanel.proposal.patch || ""
                    }
                    ReadableBlock {
                        objectName: "workflowBuildRepairVerification"
                        visible: !!buildRepairPanel.proposal.result; Layout.fillWidth: true; heading: "修复后的验证结果"
                        readonly property var selection: buildRepairPanel.verification.selection || ({})
                        readonly property var tests: buildRepairPanel.verification.tests || ({})
                        value: root.text(buildRepairPanel.verification.summary)
                            + (buildRepairPanel.verification.selection
                                ? "\n源码目录：" + root.text(selection.cmake_source_dir)
                                    + "\n生成器：" + (selection.generator || "默认") + " · 构建配置：" + (selection.configuration || "默认")
                                    + "\n预设（配置 / 构建 / 测试）：" + [selection.configure_preset || "默认",
                                        selection.build_preset || "默认", selection.test_preset || "默认"].join(" / ")
                                : "")
                            + (buildRepairPanel.verification.tests
                                ? "\nCTest 通过 " + tests.passed + " 项，失败 " + tests.failed + " 项，跳过 " + tests.skipped + " 项。"
                                : "")
                    }
                    Controls.LongText {
                        visible: !!buildRepairPanel.proposal.result; Layout.fillWidth: true
                        title: "验证命令与详细结果"; text: JSON.stringify(buildRepairPanel.proposal.result || {}, null, 2)
                    }
                    GridLayout {
                        Layout.fillWidth: true; columns: 2; columnSpacing: Theme.spaceXs
                        enabled: buildRepairPanel.canAct
                        Repeater {
                            model: [{id:"propose", state:"available", title:"生成修复方案"},
                                    {id:"approve", state:"pending", title:"批准并修复"},
                                    {id:"reject", state:"pending", title:"拒绝修复"},
                                    {id:"resume", state:"interrupted", title:"恢复修复"},
                                    {id:"continue", state:"verified", title:"从新基线继续原任务"}]
                            delegate: BuildRepairButton {
                                required property var modelData
                                objectName: "buildRepair_" + operation
                                operation: modelData.id; text: modelData.title; proposal: buildRepairPanel.proposal
                                visible: modelData.state === buildRepairPanel.repairStatus || (operation === "propose"
                                    && ["pending","failed","rejected"].includes(buildRepairPanel.repairStatus))
                                highlighted: operation === "approve" || operation === "continue"
                                danger: operation === "reject"
                            }
                        }
                        Controls.ActionButton {
                            visible: buildRepairPanel.repairStatus === "continued"; text: "打开后续任务"
                            onClicked: root.mission.selectMission(buildRepairPanel.proposal.continued_task_id)
                        }
                        Controls.ActionButton { flat: true; text: "刷新修复状态"; onClicked: buildRepairPanel.client.refresh() }
                    }
                }
                Label {
                    visible: !!root.nodeId && !root.artifacts.length && !root.approvalNode && !root.deliveryNode && !root.pausedNode
                    text: root.node.status === "pending" ? "节点尚未开始，完成后可在这里查看本节点的具体结果。"
                        : root.node.status === "running" ? "节点正在执行，产物生成后会自动更新。"
                        : root.node.status === "skipped" ? "当前执行路径已跳过该节点。"
                        : "本节点没有独立产物，可查看上方摘要与执行状态。"
                    color: Theme.muted; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                }
                ApprovalPanel { mission: root.mission; visible: root.approvalNode; Layout.fillWidth: true }
                Controls.Panel {
                    id: scopePanel
                    objectName: "workflowScopePanel"
                    visible: structured
                    Layout.fillWidth: true
                    readonly property var proposal: Flow.scopeProposal(root.mission, root.node)
                    readonly property bool structured: !!proposal.status
                    readonly property var reviewedRevision: proposal.revision
                    onReviewedRevisionChanged: {
                        if (reviewedRevision && detailsScroll.contentItem) detailsScroll.contentItem.contentY = 0
                    }
                    readonly property bool rejected: proposal.status === "rejected"
                    readonly property var proposedSpec: W.artifactById(root.mission.artifacts, proposal.task_spec_artifact_id)
                    readonly property var proposedPlan: W.artifactById(root.mission.artifacts, proposal.plan_artifact_id)
                    readonly property var originalSpec: W.artifactById(root.mission.artifacts, (proposedSpec.parentArtifactIds || [])[0])
                    readonly property var originalPlan: W.artifactById(root.mission.artifacts, (proposedPlan.parentArtifactIds || [])[1])
                    readonly property bool bundleMatches: structured && proposedSpec.contentHash === proposal.task_spec_hash
                        && proposedPlan.contentHash === proposal.plan_hash && !!originalSpec.content && !!originalPlan.content
                        && (proposedPlan.parentArtifactIds || [])[0] === proposedSpec.artifactId
                        && proposedPlan.content.task_spec_artifact_id === proposedSpec.artifactId
                        && originalPlan.content.task_spec_artifact_id === originalSpec.artifactId
                    title: rejected ? "扩围申请已拒绝" : "文件扩围审批"
                    subtitle: structured ? "修订 " + proposal.revision + " · 第 " + proposal.attempt + " 次尝试" : ""
                    function step(id) {
                        return ((originalPlan.content || {}).steps || []).find(function(item) { return item.step_id === id }) || {}
                    }
                    Label {
                        visible: scopePanel.rejected || !scopePanel.bundleMatches
                        Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; color: Theme.warning; textFormat: Text.PlainText
                        text: !root.mission.synchronized ? "正在同步当前节点…"
                            : scopePanel.rejected ? "任务保持暂停。可继续查看已保存的改动，或取消任务。"
                            : "原范围或计划尚未核对，请刷新任务后重新审阅。"
                    }
                    ReadableBlock {
                        objectName: "workflowScopeOriginal"; visible: scopePanel.structured; Layout.fillWidth: true
                        heading: "原文件范围"
                        value: scopePanel.structured ? (scopePanel.originalSpec.content
                            ? root.list(scopePanel.originalSpec.content.allowed_scope.path_patterns) : "正在读取原范围…")
                            + "\n原文件数量上限：" + scopePanel.proposal.previous_max_changed_files
                            + "\n申请的文件数量上限：" + scopePanel.proposal.max_changed_files : ""
                    }
                    ReadableBlock {
                        objectName: "workflowScopeFiles"; visible: scopePanel.structured; Layout.fillWidth: true
                        heading: "申请新增的文件"
                        value: (scopePanel.proposal.files || []).map(function(file) {
                            var step = scopePanel.step(file.plan_step_id)
                            return file.path + "\n原因：" + file.reason
                                + "\n计划步骤：" + file.plan_step_id + (step.action ? " · " + step.action : "")
                                + (step.expected_files ? "\n步骤原定文件：" + root.list(step.expected_files) : "")
                                + "\n对应验收：" + root.list(file.acceptance_criteria_ids)
                        }).join("\n\n")
                    }
                    ReadableBlock {
                        objectName: "workflowScopeReplay"; visible: scopePanel.structured; Layout.fillWidth: true
                        heading: scopePanel.rejected ? "原申请的检查点" : "批准后的执行方式"
                        value: scopePanel.rejected ? scopePanel.proposal.checkpoint_id
                            : scopePanel.structured ? "从进入此节点时的检查点重新执行，保留先前已完成的节点。"
                            + (scopePanel.proposal.partial_change_set_artifact_id
                                ? "\n本轮部分改动会从工作区撤回，已保存的差异仍可查看。" : "\n本轮没有已保存的部分改动。")
                            + "\n检查点：" + scopePanel.proposal.checkpoint_id : ""
                    }
                    PagedText {
                        objectName: "workflowScopeDiff"; visible: !!scopePanel.proposal.partial_change_set_artifact_id
                        Layout.fillWidth: true; heading: "本轮已保存的差异"; value: scopePanel.proposal.partial_patch || ""
                    }
                    Controls.LongText {
                        visible: scopePanel.structured; Layout.fillWidth: true; title: "后端重做说明"
                        text: scopePanel.proposal.replay_behavior || ""; monospace: false; maximumHeight: 160
                    }
                    Label {
                        visible: !!text; Layout.fillWidth: true; text: root.mission.approval.error
                        wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText; color: Theme.warning
                    }
                    RowLayout {
                        visible: scopePanel.proposal.status === "pending"; Layout.fillWidth: true
                        enabled: scopePanel.bundleMatches && root.mission.approval.scopeAvailable
                        ScopeDecisionButton {
                            objectName: "workflowScopeApprove"; text: "批准扩围"; highlighted: true
                            proposal: scopePanel.proposal; approve: true
                        }
                        ScopeDecisionButton {
                            objectName: "workflowScopeReject"; text: "拒绝扩围"; danger: true
                            proposal: scopePanel.proposal; approve: false
                        }
                    }
                }
                Controls.ActionButton {
                    objectName: "workflowScopeCancel"; text: "取消任务"; danger: true
                    visible: root.pausedNode && (!scopePanel.structured || scopePanel.rejected)
                    enabled: root.mission.synchronized && !root.mission.busy
                    onClicked: root.cancelRequested()
                }
                DeliveryPanel { id: delivery; mission: root.mission; visible: root.deliveryNode; Layout.fillWidth: true }
                ReadableBlock {
                    visible: root.deliveryNode && !!value; Layout.fillWidth: true; heading: "使用说明"
                    value: delivery.bundle.usage_instructions || ""
                }
                Controls.ActionButton {
                    id: reportToggle
                    objectName: "workflowRevisionReports"
                    visible: root.revisionReports.length > 0; Layout.fillWidth: true; checkable: true
                    text: (checked ? "收起" : "查看") + "修订报告记录 · " + root.revisionReports.length + " 份"
                }
                Controls.AppComboBox {
                    id: reportChoice
                    objectName: "workflowRevisionReportChoice"
                    visible: reportToggle.visible && reportToggle.checked; Layout.fillWidth: true
                    Accessible.name: "选择只读修订报告"
                    model: root.revisionReports.map(item => {
                        const time = Qt.formatDateTime(new Date(item.createdAt), "yyyy-MM-dd HH:mm:ss")
                        return time + " · " + root.knownArtifactTitle(item.artifactType) + " · " + root.reportLabel(item.content)
                    })
                }
                Repeater {
                    model: {
                        if (!root.approvalNode && !root.deliveryNode) return root.artifacts
                        const reports = root.selectedReport ? [root.selectedReport].concat(root.candidateReports) : root.candidateReports
                        return reports.concat(root.artifacts.filter(function(item) {
                            const type = root.artifactType(item)
                            return !root.knownArtifactTitle(type) || (root.historicalDelivery && type === "DeliveryBundle")
                        }))
                    }
                    delegate: Controls.Panel {
                        id: artifactPanel
                        required property var modelData
                        readonly property var artifact: modelData
                        readonly property var artifactData: artifact.content || ({})
                        readonly property string kind: root.artifactType(artifact)
                        readonly property var files: kind === "ChangeSet" ? artifactData.files || [] : []
                        readonly property var commands: kind === "ValidationReport" ? artifactData.commands || [] : []
                        readonly property var evidence: kind === "EvidenceBundle" ? artifactData.items || [] : []
                        property int selectedFile: 0
                        property int selectedCommand: 0
                        property int selectedEvidence: 0
                        readonly property var file: files[selectedFile] || ({})
                        readonly property var command: commands[selectedCommand] || ({})
                        readonly property var evidenceItem: evidence[selectedEvidence] || ({})
                        objectName: "workflowArtifactPanel"
                        Layout.fillWidth: true
                        readonly property string knownTitle: root.knownArtifactTitle(kind)
                        title: root.historicalDelivery && kind === "DeliveryBundle" ? "此节点的历史交付包"
                             : root.selectedReport && artifact.artifactId === root.selectedReport.artifactId ? "修订记录（只读） · " + knownTitle
                             : root.deliveryNode && knownTitle ? "当前候选 · " + knownTitle : knownTitle || kind
                        subtitle: knownTitle ? "" : "当前客户端暂不支持详情"
                        Controls.ActionButton {
                            objectName: "workflowHistoricalDeliveryChanges"
                            visible: root.historicalDelivery && artifactPanel.kind === "DeliveryBundle"
                            text: "查看此交付包的历史变更"
                            icon.source: Theme.icon("history")
                            onClicked: root.openChanges(root.nodeId, root.node.attempt)
                        }
                        Repeater {
                            model: root.sections(artifactPanel.artifact)
                            delegate: ReadableBlock {
                                required property var modelData
                                Layout.fillWidth: true; heading: modelData.title; value: modelData.value
                            }
                        }
                        ColumnLayout {
                            visible: artifactPanel.evidence.length > 0; Layout.fillWidth: true; spacing: Theme.spaceSm
                            Controls.AppComboBox {
                                objectName: "workflowEvidenceSelect"
                                Layout.fillWidth: true; model: artifactPanel.evidence.map(function(item) { return item.evidence_id + " · " + (item.path || item.source) })
                                Accessible.name: "选择本节点证据"
                                onActivated: artifactPanel.selectedEvidence = currentIndex
                            }
                            ReadableBlock {
                                Layout.fillWidth: true; heading: "证据内容"
                                value: root.text(artifactPanel.evidenceItem.claim) + "\n来源：" + root.text(artifactPanel.evidenceItem.source)
                                    + (artifactPanel.evidenceItem.path ? "\n路径：" + artifactPanel.evidenceItem.path : "")
                                    + (artifactPanel.evidenceItem.start_line ? "\n行号：" + artifactPanel.evidenceItem.start_line + "–" + artifactPanel.evidenceItem.end_line : "")
                                    + "\n可信度：" + root.text(artifactPanel.evidenceItem.confidence) + "\n依据：" + root.text(artifactPanel.evidenceItem.reason)
                            }
                        }
                        ColumnLayout {
                            visible: artifactPanel.files.length > 0; Layout.fillWidth: true; spacing: Theme.spaceSm
                            Label { text: "本节点修改 · " + artifactPanel.files.length + " 个文件"; color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere }
                            Controls.AppComboBox {
                                objectName: "workflowFileSelect"
                                Layout.fillWidth: true; model: artifactPanel.files.map(function(file) { return file.path })
                                Accessible.name: "选择本节点修改文件"
                                onActivated: artifactPanel.selectedFile = currentIndex
                            }
                            ReadableBlock {
                                Layout.fillWidth: true; heading: "文件信息"; maximumHeight: 150
                                value: root.text(artifactPanel.file.path) + "\n变更：" + root.text(artifactPanel.file.change_type)
                                    + "\n对应步骤：" + root.list(artifactPanel.file.plan_step_ids) + "\n对应验收：" + root.list(artifactPanel.file.acceptance_criteria_ids)
                            }
                        }
                        ColumnLayout {
                            visible: artifactPanel.commands.length > 0; Layout.fillWidth: true; spacing: Theme.spaceSm
                            Controls.AppComboBox {
                                objectName: "workflowCommandSelect"
                                Layout.fillWidth: true; model: artifactPanel.commands.map(function(command) { return (command.exit_code === 0 ? "通过 · " : "失败 · ") + command.command_summary })
                                Accessible.name: "选择本节点验证命令"
                                onActivated: artifactPanel.selectedCommand = currentIndex
                            }
                            ReadableBlock {
                                Layout.fillWidth: true; heading: "命令信息"; maximumHeight: 150
                                value: root.text(artifactPanel.command.command_summary) + "\n退出码：" + root.text(artifactPanel.command.exit_code)
                                    + "\n开始：" + root.text(artifactPanel.command.started_at) + "\n结束：" + root.text(artifactPanel.command.finished_at)
                            }
                            PagedText { objectName: "workflowNodeCommandOutput"; Layout.fillWidth: true; heading: "命令输出"; value: artifactPanel.command.output_summary || "" }
                        }
                        Controls.LongText {
                            Layout.fillWidth: true; title: "产物标识与版本"; maximumHeight: 150
                            text: "产物 ID：" + (artifactPanel.artifact.artifactId || artifactPanel.artifact.artifact_id || "—")
                                + "\n来源节点：" + (artifactPanel.artifact.producerNode || artifactPanel.artifact.producer_node || "—")
                                + "\n内容 Hash：" + (artifactPanel.artifact.contentHash || artifactPanel.artifact.content_sha256 || "—")
                        }
                    }
                }
                Controls.Panel {
                    visible: root.recoveryAvailable
                    Layout.fillWidth: true; title: "任务恢复"
                    Label { text: "先检查恢复方案，核对当前修订与恢复动作后再确认。"; color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere }
                    Controls.ActionButton { objectName: "workflowRecoveryPreview"; text: "检查恢复方案"; enabled: root.mission.synchronized && !root.mission.busy; onClicked: root.mission.prepareRecovery() }
                    ReadableBlock {
                        objectName: "workflowRecoveryPlan"; visible: !!root.recoveryPlan.revision
                        Layout.fillWidth: true; heading: "恢复预览"
                        value: {
                            var plan = root.recoveryPlan
                            if (!plan.revision) return ""
                            var lines = ["当前修订：" + plan.revision]
                            if (plan.blocked_reason) {
                                if (plan.blocked_node_id) lines.push("阻塞节点：" + Flow.nodeTitle({nodeId: plan.blocked_node_id}) + "（" + plan.blocked_node_id + "）")
                                lines.push("阻塞原因：" + (plan.blocked_detail || plan.blocked_reason))
                                if (plan.blocked_detail) lines.push("原因代码：" + plan.blocked_reason)
                            }
                            if (plan.checkpoint_id) lines.push("检查点：" + plan.checkpoint_id)
                            if ((plan.checks || []).length) lines.push("已检查：" + plan.checks.join("、"))
                            var actionLabels = {reuse_checkpoint:"复用检查点", complete_intent:"补全检查点",
                                adopt_changes:"采用已验证的改动", rerun_validation:"重新验证", rollback_writer:"回到检查点并重新执行",
                                retry_frozen:"按原计划重试", delivery_approval:"再次确认交付"}
                            for (var action of (plan.actions || [])) {
                                lines.push(Flow.nodeTitle({nodeId: action.node_id}) + " · " + (actionLabels[action.action] || action.action)
                                    + (action.checkpoint_id ? "（" + action.checkpoint_id + "）" : ""))
                            }
                            return lines.join("\n")
                        }
                    }
                    Controls.ActionButton {
                        objectName: "workflowRecoveryConfirm"; text: "确认恢复"; visible: !!root.recoveryPlan.token && !root.recoveryPlan.blocked_reason
                        enabled: root.mission.synchronized && !root.mission.busy && visible
                        property string pressedToken: ""
                        onPressed: pressedToken = root.recoveryPlan.token
                        onCanceled: pressedToken = ""
                        onClicked: {
                            if (pressedToken && pressedToken === root.recoveryPlan.token) root.mission.confirmRecovery()
                            pressedToken = ""
                        }
                    }
                }
                Controls.ActionButton {
                    objectName: "workflowRetryNode"; text: "重试此节点"; visible: root.hasAction("retry")
                    enabled: root.mission.synchronized && !root.mission.busy; onClicked: root.mission.retry(root.nodeId)
                }
                Controls.LongText {
                    objectName: "workflowNodeMore"; visible: !!root.nodeId; Layout.fillWidth: true
                    title: "更多节点信息"; maximumHeight: 220
                    text: "节点 ID：" + root.nodeId + "\n执行者：" + (root.node.agentId || "系统")
                        + "\n依赖：" + root.list(root.node.dependencies) + "\n尝试次数：" + (root.node.attempt || 0)
                        + "\n耗时：" + ((root.node.metrics || {}).duration_ms || 0) + " ms"
                        + "\n模型调用：" + ((root.node.metrics || {}).model_calls || 0) + "\n工具调用：" + ((root.node.metrics || {}).tool_calls || 0)
                        + "\nToken：" + ((root.node.metrics || {}).total_tokens || 0)
                }
                Item { Layout.preferredHeight: Theme.spaceSm }
            }
        }
    }
}
