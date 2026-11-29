import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../panels" as Controls
import "../panels/Theme.js" as Theme
import "WorkbenchUi.js" as W

Controls.Panel {
    id: root
    required property var mission
    readonly property var analysis: W.artifact(mission.artifacts, "EvidenceBundle")
    readonly property bool hasAnalysis: !!analysis.artifactId
    title: "证据"
    subtitle: mission.evidence.count + " 条"
    objectName: "evidencePanel"
    StateNotice { mission: root.mission; hasData: root.hasAnalysis; emptyText: "尚无证据。"; Layout.fillWidth: true }
    Label {
        objectName: "missionEmptyEvidenceNotice"; visible: root.hasAnalysis && root.mission.evidence.count === 0
        text: W.emptyEvidenceText(root.mission.snapshot)
        color: W.isBootstrap(root.mission.snapshot) ? Theme.secondary : Theme.warning
        Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
    }
    Controls.LongText {
        objectName: "missionEvidenceSummary"; visible: root.hasAnalysis
        Layout.fillWidth: true; title: "分析结论"; text: (root.analysis.content || {}).summary || ""; monospace: false
    }
    Repeater { model: root.mission.evidence
        delegate: ColumnLayout {
            required property var record
            Layout.fillWidth: true; spacing: Theme.spaceXs
            Label { text: record.evidenceId + " · " + record.claim; font.weight: Font.DemiBold; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText }
            Label {
                id: sourcePreview
                font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeSm
                text: (record.path || "来源：" + record.source) + (record.startLine ? ":" + record.startLine + "–" + record.endLine : "")
                color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere
                maximumLineCount: 2; elide: Text.ElideMiddle; textFormat: Text.PlainText
            }
            Controls.LongText {
                visible: sourcePreview.truncated || sourcePreview.text.length > 80
                Layout.fillWidth: true; title: "证据来源"; text: sourcePreview.text
            }
            Label { visible: !!record.reason; text: record.reason || ""; color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText }
            Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: Theme.border }
        }
    }
}
