import QtQuick
import QtQuick.Controls.impl
import "Theme.js" as Theme

// Use the same mask renderer as Qt Quick Controls buttons.
Item {
    id: glyph
    required property string name
    property color tint: Theme.secondary
    property int size: 18
    implicitWidth: size
    implicitHeight: size
    Accessible.ignored: true

    IconImage {
        anchors.centerIn: parent
        width: glyph.size
        height: glyph.size
        sourceSize: Qt.size(width, height)
        source: Theme.icon(glyph.name)
        color: glyph.tint
    }
}
