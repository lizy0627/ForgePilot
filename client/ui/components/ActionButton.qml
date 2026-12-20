import QtQuick
import QtQuick.Controls
import "Theme.js" as Theme

Button {
    id: control
    property bool danger: false
    property real cornerRadius: Theme.radiusMd
    readonly property string styleRole: danger ? "danger" : highlighted ? "primary" : checked ? "selected" : flat ? "flat" : "secondary"
    hoverEnabled: true
    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontSizeMd
    font.weight: highlighted || checked ? Font.DemiBold : Font.Normal
    spacing: 7
    padding: Theme.spaceSm
    // Keep the pointer hit area stable as the button face responds to a press.
    readonly property bool animate: Theme.motionEnabled(control.Window.window)
    HoverHandler { cursorShape: control.enabled ? Qt.PointingHandCursor : Qt.ArrowCursor }
    horizontalPadding: display === AbstractButton.IconOnly ? Theme.spaceSm : Theme.spaceMd
    icon.width: 18
    icon.height: 18
    readonly property color foreground: !enabled ? Theme.disabledText : danger ? Theme.danger : highlighted ? Theme.onAccent : checked ? Theme.accent : flat && !hovered && !visualFocus ? Theme.secondary : Theme.text
    icon.color: foreground
    palette.buttonText: foreground
    Accessible.name: text
    ToolTip.visible: enabled && hovered && display === AbstractButton.IconOnly
    ToolTip.text: Accessible.name
    ToolTip.delay: 650
    background: Rectangle {
        implicitWidth: control.display === AbstractButton.IconOnly ? Theme.controlHeight : 68
        implicitHeight: Theme.controlHeight
        radius: control.cornerRadius
        scale: control.down && control.animate ? 0.975 : 1
        Behavior on scale {
            enabled: control.animate
            NumberAnimation { duration: Theme.fast; easing.type: Easing.OutCubic }
        }
        Rectangle {
            anchors { top: parent.top; horizontalCenter: parent.horizontalCenter }
            width: Math.max(0, parent.width - 2 * parent.radius)
            height: 1
            color: "white"
            opacity: control.highlighted && control.enabled && !control.down ? (control.hovered ? 0.65 : 0.28) : 0
            Behavior on opacity { enabled: control.animate; NumberAnimation { duration: Theme.fast } }
        }
        color: Theme.buttonFill(control, control.styleRole)
        border.width: control.visualFocus || control.down ? 2 : 1
        border.color: Theme.buttonBorder(control, control.styleRole)
        Rectangle {
            visible: control.enabled && control.visualFocus && control.highlighted
            anchors.fill: parent
            anchors.margins: 2
            radius: Math.max(0, parent.radius - 2)
            color: Theme.transparent
            border.color: Theme.onAccent
        }
    }
}
