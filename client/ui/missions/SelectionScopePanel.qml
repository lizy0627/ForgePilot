pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme

RowLayout {
    id: root
    required property var mission
    Layout.margins: Theme.spaceSm
    onVisibleChanged: if (!visible) dialog.close()
    Label {
        Layout.fillWidth: true
        text: "继续修改需要新增文件权限"
        wrapMode: Text.Wrap
        color: Theme.warning
    }
    Controls.ActionButton {
        objectName: "changeReaderScopeRequest"
        text: "查看扩围申请"
        enabled: root.mission.approval.scopeAvailable
        onClicked: dialog.open()
        Controls.AppDialog {
            id: dialog
            parent: Overlay.overlay
            anchors.centerIn: parent
            modal: true
            width: Math.min(680, parent.width - 32)
            height: Math.min(700, parent.height - 32)
            standardButtons: Dialog.Close
            contentItem: Controls.AppScrollView {
                id: scroll
                clip: true
                contentWidth: availableWidth
                ScopeExpansionPanel {
                    width: scroll.availableWidth
                    mission: root.mission
                    proposal: root.mission.approval.scopeExpansion
                    onProposalChanged: if (scroll.contentItem) scroll.contentItem.contentY = 0
                }
            }
        }
    }
}
