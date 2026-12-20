pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import "Theme.js" as Theme

ComboBox {
    id: control
    hoverEnabled: true
    font.family: Theme.fontFamily
    font.pixelSize: Theme.fontSizeMd
    leftPadding: Theme.spaceMd
    rightPadding: Theme.spaceXl + Theme.spaceMd
    topPadding: Theme.spaceSm
    bottomPadding: Theme.spaceSm

    contentItem: Label {
        text: control.displayText
        font: control.font
        color: control.enabled ? Theme.text : Theme.disabledText
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }
    indicator: Glyph {
        x: control.width - width - Theme.spaceMd
        y: (control.height - height) / 2
        size: 16
        name: "chevron-down"
        tint: !control.enabled ? Theme.disabledText : control.popup.visible ? Theme.accent : Theme.secondary
        rotation: control.popup.visible ? 180 : 0
        Behavior on rotation {
            enabled: Theme.motionEnabled(control.Window.window)
            NumberAnimation { duration: Theme.settle; easing.type: Easing.OutCubic }
        }
    }
    background: Rectangle {
        implicitWidth: 180
        implicitHeight: Theme.controlHeight
        radius: Theme.radiusMd
        color: !control.enabled ? Theme.disabled : control.down ? Theme.pressed : control.hovered ? Theme.raised : Theme.input
        border.width: control.activeFocus ? 2 : 1
        border.color: !control.enabled ? Theme.disabled : control.activeFocus ? Theme.focusRing
            : control.hovered ? Theme.accent : Theme.fieldEdge
    }
    delegate: ItemDelegate {
        id: option
        required property int index
        width: control.width - Theme.spaceXs * 2
        text: control.textAt(index)
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSizeMd
        leftPadding: Theme.spaceMd
        palette.text: Theme.text
        hoverEnabled: true
        highlighted: control.highlightedIndex === index
        readonly property string styleRole: control.currentIndex === index ? "selected" : "flat"
        background: Rectangle {
            radius: Theme.radiusSm
            color: option.highlighted && !option.hovered && !option.down ? Theme.accentSubtle : Theme.buttonFill(option, option.styleRole)
            border.width: option.visualFocus || option.down ? 2 : 1
            border.color: option.highlighted && !option.hovered ? Theme.focusRing : Theme.buttonBorder(option, option.styleRole)
            Rectangle {
                visible: option.styleRole === "selected"
                anchors { left: parent.left; leftMargin: 4; verticalCenter: parent.verticalCenter }
                width: 3; height: 14; radius: 1.5
                color: Theme.accent
            }
        }

    }
    popup: Popup {
        y: control.height + Theme.spaceXs
        margins: Theme.spaceSm
        width: control.width
        implicitHeight: Math.min(contentItem.implicitHeight + topPadding + bottomPadding, 280)
        padding: Theme.spaceXs
        contentItem: ListView {
            clip: true
            implicitHeight: contentHeight
            model: control.delegateModel
            currentIndex: control.highlightedIndex
            ScrollBar.vertical: AppScrollBar {}
        }
        background: Rectangle {
            color: Theme.raised
            border.color: Theme.controlEdge
            radius: Theme.radiusMd
        }
    }
}
