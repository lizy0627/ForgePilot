pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme

ColumnLayout {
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
