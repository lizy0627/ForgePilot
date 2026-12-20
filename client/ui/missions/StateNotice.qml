import QtQuick
import QtQuick.Controls
import "../components/Theme.js" as Theme
import "WorkbenchUi.js" as W

Label {
    id: notice
    required property var mission
    property bool hasData: false
    property string emptyText: "暂无内容。"
    readonly property string viewState: W.state(mission, hasData)
    visible: viewState !== "ready" && (viewState !== "completed" || !hasData)
    text: W.stateText(viewState, emptyText)
    color: viewState === "error" ? Theme.danger
        : ["interrupted", "degraded", "awaiting_human"].includes(viewState) ? Theme.warning : Theme.secondary
    leftPadding: Theme.spaceMd
    rightPadding: Theme.spaceMd
    topPadding: Theme.spaceSm
    bottomPadding: Theme.spaceSm
    font.pixelSize: Theme.fontSizeSm
    textFormat: Text.PlainText
    wrapMode: Text.Wrap
    Accessible.name: text
    background: Rectangle {
        radius: Theme.radiusSm
        color: Qt.rgba(notice.color.r, notice.color.g, notice.color.b, 0.09)
    }
}
