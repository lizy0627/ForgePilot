import QtQuick
import QtQuick.Controls
import "Theme.js" as Theme

Dialog {
    id: control
    palette: DarkPalette {}
    focus: true
    padding: Theme.spaceLg
    spacing: Theme.spaceSm
    header: Label {
        visible: control.title.length > 0
        text: control.title
        textFormat: Text.PlainText
        elide: Text.ElideRight
        color: Theme.text
        font.family: Theme.fontFamily
        font.pixelSize: Theme.fontSizeLg
        font.weight: Font.DemiBold
        leftPadding: Theme.spaceLg
        rightPadding: Theme.spaceLg
        topPadding: Theme.spaceLg
    }
    background: Rectangle {
        color: Theme.panel
        radius: Theme.radiusLg
        border.color: Theme.border
    }
    footer: AppDialogButtonBox {
        visible: count > 0
    }
    // Animate only the scrim so the foreground is immediately legible and
    // opening the dialog never delays an onOpened handler or keyboard input.
    Overlay.modal: Rectangle {
        color: Theme.scrim
        NumberAnimation on opacity {
            running: Theme.motionEnabled(control.parent ? control.parent.Window.window : null)
            from: 0.75; to: 1; duration: Theme.settle; easing.type: Easing.OutCubic
        }
    }
}
