import QtQuick
import QtQuick.Controls
import "Theme.js" as Theme

DialogButtonBox {
    padding: Theme.spaceMd
    spacing: Theme.spaceSm
    delegate: ActionButton {}
    background: Rectangle { color: Theme.transparent; Rectangle { width: parent.width; height: 1; color: Theme.hairline } }
}
