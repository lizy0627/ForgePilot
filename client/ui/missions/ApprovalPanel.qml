import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme
import "WorkbenchUi.js" as W
import "WorkflowUi.js" as Flow

Controls.Panel {
    id: root
    required property var mission
    readonly property var review: mission.approval.review || ({})
    readonly property var taskArtifact: W.artifactById(mission.artifacts, review.task_spec_artifact_id)
    readonly property var planArtifact: W.artifactById(mission.artifacts, review.plan_artifact_id)
    readonly property var spec: taskArtifact.content || ({})
    readonly property var plan: planArtifact.content || ({})
    readonly property bool bundleMatches: !!review.review_hash && taskArtifact.contentHash === review.task_spec_hash && planArtifact.contentHash === review.plan_hash
    property var seenReviews: ({})
    property string changeNotice: ""
    title: "方案审批"
    subtitle: root.review.revision ? "修订 " + root.review.revision : ""
    objectName: "approvalPanel"
    function noticeReview() {
        var id = mission.taskId;
        if (!id || !review.review_hash) return;
        var old = seenReviews[id];
        var now = {revision: review.revision, task: review.task_spec_hash, plan: review.plan_hash, scope: review.scope_hash};
        if (!old || mission.status !== "awaiting_human") changeNotice = "";
        if (old && mission.status === "awaiting_human"
                && (old.task !== now.task || old.plan !== now.plan || old.scope !== now.scope)) {
            changeNotice = "审批包已变化：修订 " + old.revision + " → " + now.revision
                + (old.task !== now.task ? "，任务说明已变化" : "")
                + (old.plan !== now.plan ? "，实施计划已变化" : "")
                + (old.scope !== now.scope ? "，修改范围已变化" : "") + "。请重新审阅。";
        }
        seenReviews[id] = now;
    }
    onReviewChanged: Qt.callLater(noticeReview)
    Label { visible: !!root.changeNotice; text: root.changeNotice; color: Theme.warning; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText }
    StateNotice { mission: root.mission; hasData: !!root.review.review_hash; emptyText: "当前没有待审阅的审批包。"; Layout.fillWidth: true }
    ColumnLayout {
        id: approvalDetails
        objectName: "missionApprovalDetails"
        visible: !!root.review.review_hash
        Layout.fillWidth: true; spacing: Theme.spaceSm
        readonly property var scope: root.spec.allowed_scope || ({})
        readonly property var policy: root.spec.test_policy || ({})
        readonly property var dataPolicy: root.spec.data_policy || ({})
        readonly property var steps: root.plan.steps || []
        // Build the on-screen summary and the copyable audit record from the same revision.
        readonly property var fields: [
            { label: "任务", value: root.spec.title || "待加载" },
            { label: "目标", value: root.spec.objective || "待加载" },
            { label: "允许范围", tone: Theme.success,
              value: W.lines(scope.path_patterns) + "，最多修改 " + (scope.max_changed_files ?? "—") + " 个文件" },
            { label: "禁止范围", tone: Theme.danger, value: W.lines(root.spec.forbidden_scope) },
            { label: "实施计划", value: [root.plan.summary || "待加载"].concat(steps.map((step, i) =>
                (i + 1) + ". " + step.action
                + (step.expected_files.length ? "\n预计修改 " + W.lines(step.expected_files) : "")
                + "\n验证方式 " + W.lines(step.verification.map(Flow.verificationLabel)))).join("\n") },
            { label: "验收条件", value: (root.spec.acceptance_criteria || []).map((item, i) =>
                (i + 1) + ". " + item.description + "（" + Flow.verificationLabel(item.verification) + "）").join("\n") || "待加载" },
            { label: "测试策略", value: "既有测试只读 " + (policy.existing_tests_read_only ? "是" : "否")
                + " · 允许新增测试 " + (policy.allow_new_tests ? "是" : "否")
                + " · 可改既有测试 " + W.lines(policy.modifiable_existing_test_patterns) },
            { label: "数据范围", value: "云端模型 " + (dataPolicy.cloud_model_allowed ? "允许" : "禁止")
                + " · 外部 MCP " + (dataPolicy.external_mcp_allowed ? "允许" : "禁止") },
            { label: "风险", tone: Theme.warning, value: Flow.riskLabel(root.spec.risk_level) + " · " + W.lines(root.spec.risks)
                + "\n" + steps.map((s, i) => "步骤 " + (i + 1) + " · " + s.risk).join("\n") }
        ]
        readonly property string text: fields.map(field => field.label + "：" + field.value).join("\n")
            + "\n当前修订：" + (root.review.revision || "—")
            + "\nTaskSpec Hash：" + (root.review.task_spec_hash || "—")
            + "\nPlan Hash：" + (root.review.plan_hash || "—")
            + "\n范围 Hash：" + (root.review.scope_hash || "—")
        Repeater {
            model: approvalDetails.fields
            delegate: RowLayout {
                id: line
                required property var modelData
                Layout.fillWidth: true; spacing: Theme.spaceMd
                Label {
                    text: line.modelData.label; Layout.alignment: Qt.AlignTop
                    Layout.preferredWidth: 64; font.weight: Font.DemiBold
                    color: line.modelData.tone || Theme.muted
                }
                Label {
                    text: line.modelData.value; textFormat: Text.PlainText
                    Layout.fillWidth: true; Layout.minimumWidth: 0
                    wrapMode: Text.Wrap; color: Theme.text
                }
            }
        }
    }
    Controls.LongText {
        objectName: "missionApprovalFullDetails"
        visible: !!root.review.review_hash
        Layout.fillWidth: true; title: "审批包完整内容"; text: root.review.review_hash ? approvalDetails.text : ""
        monospace: false; maximumHeight: 320
    }
    Label { visible: !!root.review.review_hash && !root.bundleMatches; text: "审批内容仍在加载或哈希不匹配，请刷新后审阅。"; color: Theme.warning; Layout.fillWidth: true; wrapMode: Text.Wrap }
    Label {
        id: approvalError
        visible: !!root.mission.approval.error; text: root.mission.approval.error
        color: Theme.danger; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere
        textFormat: Text.PlainText; maximumLineCount: 4; elide: Text.ElideRight
    }
    Controls.LongText {
        visible: approvalError.visible && (approvalError.truncated || approvalError.text.length > 180)
        Layout.fillWidth: true; title: "完整审批错误"; text: approvalError.text
        monospace: false; maximumHeight: 220
    }
    component DecisionButton: Controls.ActionButton {
        required property bool approve
        property var pressedReview: null
        enabled: root.bundleMatches && root.mission.approval.available
        onPressed: pressedReview = Object.assign({}, root.review)
        onCanceled: pressedReview = null
        onClicked: {
            const reviewed = pressedReview || Object.assign({}, root.review)
            pressedReview = null
            if (approve) {
                root.mission.approval.decideExecution(reviewed.task_id, reviewed, true)
            } else {
                rejectDialog.reviewed = reviewed
                rejectDialog.open()
            }
        }
    }
    RowLayout {
        visible: !!root.review.review_hash; Layout.fillWidth: true
        DecisionButton { objectName: "missionApproveButton"; approve: true; text: "批准当前修订"; highlighted: true; icon.source: Theme.icon("check") }
        DecisionButton { objectName: "missionRejectButton"; approve: false; text: "拒绝"; danger: true }
    }
    Controls.AppDialog {
        id: rejectDialog; title: "拒绝执行方案"; modal: true; anchors.centerIn: Overlay.overlay; width: 420; implicitWidth: 420
        property var reviewed: ({})
        readonly property bool current: reviewed.task_id === root.mission.taskId
            && reviewed.revision === root.review.revision && reviewed.review_hash === root.review.review_hash
            && reviewed.task_spec_hash === root.review.task_spec_hash && reviewed.plan_hash === root.review.plan_hash
            && reviewed.scope_hash === root.review.scope_hash
        padding: Theme.spaceLg
        contentItem: Label {
            wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
            text: rejectDialog.current
                ? "将拒绝任务 " + rejectDialog.reviewed.task_id + " 的修订 " + rejectDialog.reviewed.revision + " 并取消本次执行。该决定不可撤回。"
                : "任务或审批包已变化，请返回审阅当前计划。"
        }
        footer: Controls.AppDialogButtonBox {
            Controls.ActionButton { text: "返回"; DialogButtonBox.buttonRole: DialogButtonBox.RejectRole }
            Controls.ActionButton {
                objectName: "missionRejectConfirm"; text: "确认拒绝"; danger: true
                DialogButtonBox.buttonRole: DialogButtonBox.AcceptRole
                enabled: rejectDialog.current && root.bundleMatches && root.mission.approval.available
                onClicked: root.mission.approval.decideExecution(rejectDialog.reviewed.task_id, rejectDialog.reviewed, false)
            }
        }
    }
}
