pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme

Controls.AppDialog {
    id: dialog
    required property var mission
    readonly property var review: mission.changeReview
    signal reselect()
    property var draft: null
    property var entries: []
    readonly property bool history: entries.length > 0
    readonly property var target: history ? entries[records.currentIndex] : draft
    readonly property bool hasDraft: !!requirement.text.trim()
    readonly property bool stale: !history && !!draft && (draft.path !== review.path
            || draft.version_id !== review.fileVersion || draft.candidate_id !== review.candidateId)
    readonly property bool tooLong: !history && Array.from(requirement.text).length > 8192
    title: history ? "修改记录" : "让 Agent 修改这里"
    modal: true
    anchors.centerIn: Overlay.overlay
    width: Math.min(600, Overlay.overlay.width - Theme.spaceXl * 2)
    height: Math.min(470, Overlay.overlay.height - Theme.spaceXl * 2)
    closePolicy: review.revising ? Popup.NoAutoClose : Popup.CloseOnEscape
    function edit(first, last, code) {
        draft = { candidate_id: review.candidateId, version_id: review.fileVersion, path: review.path,
                  start_line: first.line, start_column: first.column, end_line: last.line, end_column: last.column,
                  selected_text: code }
        entries = []
        open()
        requirement.forceActiveFocus()
    }
    function showHistory() {
        // Keep this choice stable across candidate polling while the dialog is open.
        entries = review.feedbackHistory
        records.currentIndex = 0
        open()
    }
    Connections {
        target: dialog.review
        function onRevisionAccepted() {
            requirement.clear()
            dialog.close()
            dialog.reselect()
        }
    }
    contentItem: ColumnLayout {
        spacing: Theme.spaceSm
        Controls.AppComboBox {
            id: records
            visible: dialog.history
            Layout.fillWidth: true
            Accessible.name: "选择修改记录"
            model: dialog.entries.map(item =>
                    "第 " + item.number + " 次修订  ·  " + item.path + "  ·  " + item.candidate_id.slice(0, 8))
        }
        RowLayout {
            Layout.fillWidth: true
            Label {
                objectName: "feedbackPath"
                text: dialog.target ? dialog.target.path : ""; textFormat: Text.PlainText
                Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideMiddle
                color: Theme.secondary
                ToolTip.text: text; ToolTip.visible: truncated && hover.hovered
                HoverHandler { id: hover }
            }
            Label {
                objectName: "feedbackLines"
                text: !dialog.target ? "" : dialog.target.start_line === dialog.target.end_line
                      ? "第 " + dialog.target.start_line + " 行"
                      : "第 " + dialog.target.start_line + "–" + dialog.target.end_line + " 行"
                color: Theme.accent
            }
        }
        Controls.AppScrollView {
            Layout.fillWidth: true; Layout.fillHeight: true; Layout.preferredHeight: 120
            clip: true
            Controls.AppTextArea {
                objectName: "feedbackCode"
                readOnly: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.WrapAnywhere
                font.family: Theme.fontMono
                text: dialog.target ? dialog.target.selected_text : ""
            }
        }
        Label { text: "修改要求"; color: Theme.text; font.weight: Font.DemiBold }
        Controls.AppScrollView {
            Layout.fillWidth: true; Layout.fillHeight: true; Layout.preferredHeight: 96
            clip: true; visible: !dialog.history
            Controls.AppTextArea {
                id: requirement
                objectName: "feedbackRequirement"
                Accessible.name: "修改要求"
                readOnly: dialog.review.revising
                textFormat: TextEdit.PlainText; wrapMode: TextEdit.WrapAnywhere
                placeholderText: "描述希望 Agent 如何修改这段代码"
            }
        }
        Controls.AppScrollView {
            Layout.fillWidth: true; Layout.fillHeight: true; Layout.preferredHeight: 96
            clip: true; visible: dialog.history
            Controls.AppTextArea {
                objectName: "feedbackHistoryRequirement"
                readOnly: true; textFormat: TextEdit.PlainText; wrapMode: TextEdit.WrapAnywhere
                text: dialog.history && dialog.target ? dialog.target.requirement : ""
            }
        }
        Label {
            objectName: "feedbackNotice"
            Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
            visible: !dialog.history && !!text
            color: Theme.warning
            text: dialog.review.revising ? "正在提交…"
                  : dialog.stale ? "候选已更新，请在新版中重新确认选区。已填写的要求会保留。"
                  : dialog.tooLong ? "修改要求最多可输入 8192 个字符。"
                  : dialog.review.decisionError || (dialog.review.undoBusy ? "可先填写要求，本轮执行结束后再提交。"
                  : !dialog.review.canRevise ? "当前候选暂不可修改。" : "")
        }
        RowLayout {
            Layout.fillWidth: true
            Item { Layout.fillWidth: true }
            Controls.ActionButton {
                text: dialog.history ? "关闭" : "取消"
                enabled: !dialog.review.revising
                onClicked: {
                    if (!dialog.history) requirement.clear()
                    dialog.close()
                }
            }
            Controls.ActionButton {
                objectName: "feedbackReselect"
                text: "重新选择"; highlighted: true
                visible: dialog.stale && !dialog.review.revising
                onClicked: { dialog.reselect(); dialog.close() }
            }
            Controls.ActionButton {
                objectName: "feedbackSubmit"
                text: "提交修改"; highlighted: true
                visible: !dialog.history && !dialog.stale
                enabled: dialog.hasDraft && !dialog.tooLong && !dialog.stale && dialog.review.canRevise
                         && !dialog.mission.busy
                onClicked: {
                    const d = dialog.draft
                    dialog.review.revise(d.candidate_id, d.version_id, d.path, d.start_line, d.start_column,
                                         d.end_line, d.end_column, requirement.text.trim())
                }
            }
        }
    }
}
