pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import "../components"
import "../components/Theme.js" as Theme

Row {
    id: root
    signal chosen(string suggestion)
    spacing: Theme.spaceMd

    Repeater {
        model: [
            { id: "code", title: "解释代码", tint: Theme.info, prompt: "请解释这段代码的执行流程和关键依赖，指出需要注意的边界条件。"},
            { id: "bug", title: "排查报错", tint: Theme.warning, prompt: "请分析以下报错，列出最可能的原因和验证步骤。"},
            { id: "beaker", title: "设计测试", tint: Theme.success, prompt: "请为以下功能设计测试用例，覆盖正常路径、异常和边界条件。"}
        ]
        delegate: ActionButton {
            id: suggestion
            required property var modelData
            objectName: "promptSuggestion_" + modelData.id
            text: modelData.title
            Accessible.description: "填入提问示例，可编辑后发送"
            ToolTip.visible: hovered
            ToolTip.text: modelData.prompt
            height: 36
            horizontalPadding: Theme.spaceMd
            font.pixelSize: Theme.fontSizeSm + 1
            flat: true
            background: Rectangle {
                color: suggestion.down || suggestion.hovered ? Theme.buttonFill(suggestion, "flat") : Theme.sidebar
                radius: height / 2
                border.color: suggestion.visualFocus ? Theme.focusRing : suggestion.hovered ? Theme.controlEdge : Theme.border
            }
            contentItem: Row {
                spacing: 7
                Glyph {
                    name: suggestion.modelData.id
                    tint: suggestion.modelData.tint
                    anchors.verticalCenter: parent.verticalCenter
                    size: 17
                    scale: suggestion.hovered && suggestion.animate ? 1.12 : 1
                    Behavior on scale { enabled: suggestion.animate; NumberAnimation { duration: Theme.fast } }
                }
                Label { text: suggestion.text; font: suggestion.font; color: suggestion.foreground }
            }
            onClicked: root.chosen(modelData.prompt)
        }
    }
}
