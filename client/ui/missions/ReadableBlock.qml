pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme

ColumnLayout {
    id: block
    property string heading: ""
    property string value: ""
    property bool monospace: false
    property int maximumHeight: 220
    spacing: Theme.spaceXs
    RowLayout {
        Layout.fillWidth: true
        Label {
            text: block.heading; Layout.fillWidth: true; Layout.minimumWidth: 0
            wrapMode: Text.WrapAnywhere; color: Theme.muted; font.pixelSize: Theme.fontSizeSm
            font.weight: Font.DemiBold; textFormat: Text.PlainText
        }
        Controls.ActionButton {
            text: copied.running ? "已复制" : "复制"; flat: true; enabled: !!block.value
            icon.source: Theme.icon(copied.running ? "check" : "copy")
            font.pixelSize: Theme.fontSizeSm; Layout.preferredHeight: 30; Layout.preferredWidth: 84
            Accessible.name: text + block.heading
            Timer { id: copied; interval: 1400 }
            onClicked: { readableText.selectAll(); readableText.copy(); readableText.deselect(); copied.restart() }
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
            onTextChanged: copied.stop()
            leftPadding: block.monospace ? Theme.spaceMd : Theme.spaceXs
            rightPadding: leftPadding
            topPadding: block.monospace ? Theme.spaceSm : Theme.spaceXs
            bottomPadding: topPadding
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
