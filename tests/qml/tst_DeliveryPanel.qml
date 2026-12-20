import QtQuick
import QtTest

Item {
    id: root
    width: 460
    height: 850

    QtObject {
        id: delivery
        property bool busy: false
        readonly property bool canPreview: !busy
        readonly property bool candidateValidated: true
        readonly property bool canConfirm: !busy && !!preview.token
        property var preview: ({})
        readonly property string previewMode: preview.mode || ""
        readonly property string previewTarget: preview.target_branch || ""
        readonly property var result: ({})
        readonly property string error: ""
        readonly property string abandonBlockReason: ""
        signal changed()
        onCanConfirmChanged: changed()
        function prepare(mode, target) {
            preview = { token: "preview", mode: mode, target_branch: target }
        }
        function invalidatePreview() { preview = {} }
    }

    TestCase {
        name: "DeliveryPanel"
        when: windowShown

        function test_changeAfterPreview() {
            const component = Qt.createComponent("../../client/ui/missions/DeliveryPanel.qml")
            const mission = {
                taskId: "test", revision: 1, status: "succeeded", synchronized: true, snapshot: {},
                changeReview: { candidateStatus: "original" }, delivery: delivery
            }
            const panel = createTemporaryObject(component, root, { mission: mission, width: root.width })
            verify(panel, component.errorString())
            waitForRendering(panel)
            const mode = findChild(panel, "missionDeliveryMode")
            const target = findChild(panel, "missionDeliveryTarget")
            const preview = findChild(panel, "missionDeliveryPreviewButton")
            const confirm = findChild(panel, "missionDeliveryConfirmButton")
            mouseClick(preview)
            compare(delivery.previewMode, "patch")
            verify(confirm.visible)
            verify(mode.enabled)
            verify(target.enabled)

            mouseClick(mode)
            tryCompare(mode.popup, "opened", true)
            waitForRendering(mode.popup.contentItem)
            const squash = mode.popup.contentItem.itemAtIndex(3)
            compare(squash.text, "压缩合并到目标分支")
            mouseClick(squash)
            tryCompare(mode.popup, "visible", false)
            compare(mode.currentIndex, 3)
            verify(!delivery.canConfirm)
            verify(!confirm.visible)
            verify(!preview.enabled)

            mouseClick(target)
            keyClick(Qt.Key_Space)
            verify(!preview.enabled)
            keyClick(Qt.Key_Backspace)
            for (const letter of "main")
                keyClick(letter)
            mouseClick(preview)
            compare(delivery.previewMode, "squash")
            compare(delivery.previewTarget, "main")
            verify(confirm.visible && confirm.enabled)

            mouseClick(target)
            keyClick(Qt.Key_End)
            keyClick(Qt.Key_X)
            compare(target.text, "mainx")
            verify(!delivery.canConfirm)
            verify(!confirm.visible)
            mouseClick(preview)
            compare(delivery.previewMode, "squash")
            compare(delivery.previewTarget, "mainx")
            verify(confirm.visible && confirm.enabled)

            delivery.busy = true
            verify(!mode.enabled && !target.enabled && !confirm.enabled)
        }
    }
}
