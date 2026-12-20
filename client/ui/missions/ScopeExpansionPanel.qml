pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme
import "WorkbenchUi.js" as W

Controls.Panel {
    id: scopePanel
    objectName: "workflowScopePanel"
    visible: structured
    Layout.fillWidth: true
    required property var mission
    required property var proposal
    readonly property bool structured: !!proposal.status
    function list(items) { return (items || []).join("\n") }
    readonly property bool rejected: proposal.status === "rejected"
    readonly property var proposedSpec: W.artifactById(scopePanel.mission.artifacts, proposal.task_spec_artifact_id)
    readonly property var proposedPlan: W.artifactById(scopePanel.mission.artifacts, proposal.plan_artifact_id)
    readonly property var originalSpec: W.artifactById(scopePanel.mission.artifacts, (proposedSpec.parentArtifactIds || [])[0])
    readonly property var originalPlan: W.artifactById(scopePanel.mission.artifacts, (proposedPlan.parentArtifactIds || [])[1])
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
            scopePanel.mission.approval.decideScopeExpansion(reviewed, approve)
        }
    }
    Label {
        visible: scopePanel.rejected || !scopePanel.bundleMatches
        Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; color: Theme.warning; textFormat: Text.PlainText
        text: !scopePanel.mission.synchronized ? "正在同步当前节点…"
            : scopePanel.rejected ? "任务保持暂停。可继续查看已保存的改动，或取消任务。"
            : "原范围或计划尚未核对，请刷新任务后重新审阅。"
    }
    ReadableBlock {
        objectName: "workflowScopeOriginal"; visible: scopePanel.structured; Layout.fillWidth: true
        heading: "原文件范围"
        value: scopePanel.structured ? (scopePanel.originalSpec.content
            ? scopePanel.list(scopePanel.originalSpec.content.allowed_scope.path_patterns) : "正在读取原范围…")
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
                + (step.expected_files ? "\n步骤原定文件：" + scopePanel.list(step.expected_files) : "")
                + "\n对应验收：" + scopePanel.list(file.acceptance_criteria_ids)
        }).join("\n\n")
    }
    ReadableBlock {
        objectName: "workflowScopeReplay"; visible: scopePanel.structured; Layout.fillWidth: true
        heading: scopePanel.rejected ? "原申请的检查点" : "批准后的执行方式"
        value: scopePanel.rejected ? scopePanel.proposal.checkpoint_id
            : scopePanel.structured ? "从进入此节点时的检查点重新执行，保留先前已完成的节点。"
            + (scopePanel.proposal.partial_change_set_artifact_id
                ? "\n重新执行时不保留本轮部分改动，已保存的差异仍可查看。" : "\n本轮没有已保存的部分改动。")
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
        visible: !!text; Layout.fillWidth: true; text: scopePanel.mission.approval.error
        wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText; color: Theme.warning
    }
    RowLayout {
        visible: scopePanel.proposal.status === "pending"; Layout.fillWidth: true
        enabled: scopePanel.bundleMatches && scopePanel.mission.approval.scopeAvailable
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
