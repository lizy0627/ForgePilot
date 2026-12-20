pragma ComponentBehavior: Bound
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme
import "WorkbenchUi.js" as W

Rectangle {
    id: root
    objectName: "workflowCodeChangeReader"
    required property var mission
    required property bool deliveryNode
    signal closed()
    readonly property var review: mission.changeReview
    readonly property var lines: review.rows
    readonly property var changeStarts: lines.changeStarts
    readonly property bool full: review.availability === "full"
    readonly property bool historical: review.availability === "historical_patch_only"
    readonly property bool taskScope: !review.nodeId
    readonly property bool hasSelection: !!review.path && !!review.availability
    readonly property string candidateNotice: review.emptyCandidate ? "" : W.candidateLabel(review.candidateStatus, review.undoPending)
    readonly property bool waitingToUndo: review.undoBusy && review.candidateStatus !== "applying"
    readonly property bool compact: width < 960
    property bool wideFiles: true
    property bool narrowFiles: false
    readonly property bool filesVisible: compact ? narrowFiles : wideFiles
    property int changeIndex: -1
    readonly property real numberWidth: Math.ceil(metrics.advanceWidth(String(Math.max(1, lines.count)))) + 12
    readonly property real gutter: numberWidth + 25
    color: Theme.background
    clip: true

    FontMetrics { id: metrics; font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeMd }
    SelectionFeedbackDialog {
        id: feedback
        mission: root.mission
        onReselect: selection.clear()
    }

    function jump(index) {
        if (index < 0 || index >= changeStarts.length) return
        changeIndex = index
        oldScroll.position = 0
        newScroll.position = 0
        // Keep the preceding context visible even when the change is far into the file.
        rows.positionViewAtIndex(Math.max(0, changeStarts[index] - 3), ListView.Beginning)
    }
    function resetPosition() {
        if (changeStarts.length) jump(0)
        else {
            changeIndex = -1
            rows.positionViewAtBeginning()
        }
    }
    Connections {
        target: root.lines
        function onChanged() { Qt.callLater(root.resetPosition) }
    }
    Component.onCompleted: {
        forceActiveFocus()
        Qt.callLater(resetPosition)
    }
    Keys.onPressed: event => {
        const view = full ? rows : historical ? patch : null
        if (!view) return
        let delta = 0
        switch (event.key) {
        case Qt.Key_F7:
            if (!full || (event.modifiers !== Qt.NoModifier && event.modifiers !== Qt.ShiftModifier)) return
            jump(changeIndex + (event.modifiers === Qt.ShiftModifier ? -1 : 1))
            break
        case Qt.Key_Home: view.positionViewAtBeginning(); break
        case Qt.Key_End: view.positionViewAtEnd(); break
        case Qt.Key_Up: delta = -23; break
        case Qt.Key_Down: delta = 23; break
        case Qt.Key_PageUp: delta = -view.height; break
        case Qt.Key_PageDown: delta = view.height; break
        default: return
        }
        if (delta) {
            const last = view.originY + Math.max(0, view.contentHeight - view.height)
            view.contentY = Math.max(view.originY, Math.min(view.contentY + delta, last))
        }
        event.accepted = true
    }

    component CodeCell: Rectangle {
        id: cell
        required property int lineNumber
        required property string code
        required property bool changed
        required property bool jumpTarget
        required property bool oldSide
        required property real offset
        function columnAt(x) { return source.positionAt(x + offset) }
        readonly property string marker: !changed ? "" : oldSide ? "−" : "+"
        readonly property color diffColor: oldSide ? Theme.danger : Theme.success
        color: changed ? (oldSide ? Theme.dangerFill : Theme.successFill) : Theme.input
        clip: true
        Rectangle {
            width: root.gutter - 5; height: parent.height
            color: cell.changed ? cell.diffColor : Theme.panel
            opacity: cell.changed ? (cell.jumpTarget ? 0.2 : 0.08) : 0.72
        }
        Rectangle {
            visible: cell.jumpTarget && cell.changed
            width: 3; height: parent.height
            color: cell.diffColor
        }
        Text {
            width: root.numberWidth - 3; height: parent.height
            text: cell.lineNumber > 0 ? String(cell.lineNumber) : ""
            horizontalAlignment: Text.AlignRight; verticalAlignment: Text.AlignVCenter
            color: cell.changed ? Theme.text : Theme.muted
            font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeSm
        }
        Text {
            x: root.numberWidth; width: 19; height: parent.height; text: cell.marker
            horizontalAlignment: Text.AlignHCenter; verticalAlignment: Text.AlignVCenter
            color: cell.diffColor
            font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeMd
        }
        Item {
            x: root.gutter; width: Math.max(0, parent.width - x); height: parent.height; clip: true
            TextInput {
                id: source
                objectName: cell.oldSide ? "" : "changeReaderSource"
                x: -cell.offset; height: parent.height
                maximumLength: 2147483647
                text: cell.code; readOnly: true; autoScroll: false
                selectByMouse: false; activeFocusOnPress: false; activeFocusOnTab: false
                persistentSelection: true; selectionColor: Theme.accent; selectedTextColor: Theme.onAccent
                font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeMd
                verticalAlignment: Text.AlignVCenter; color: Theme.text
                readonly property bool marked: !cell.oldSide && cell.lineNumber > 0
                        && cell.lineNumber >= selection.first.line && cell.lineNumber <= selection.last.line
                readonly property int first: marked && cell.lineNumber === selection.first.line ? selection.first.column : 0
                readonly property int last: !marked ? 0 : cell.lineNumber === selection.last.line ? selection.last.column : length
                function highlight() {
                    if (last > first) select(first, last)
                    else deselect()
                }
                onFirstChanged: highlight()
                onLastChanged: highlight()
                onTextChanged: highlight()
                Rectangle {
                    visible: source.marked && cell.lineNumber < selection.last.line
                    x: source.width; width: metrics.advanceWidth(" "); height: source.contentHeight
                    anchors.verticalCenter: parent.verticalCenter
                    color: Theme.accent
                }
                onImplicitWidthChanged: {
                    const bar = cell.oldSide ? oldScroll : newScroll
                    if (bar && implicitWidth > bar.measured) bar.measured = implicitWidth
                }
            }
        }
    }
    component CodeScroll: Controls.AppScrollBar {
        id: bar
        required property int columns
        property real measured: 0
        readonly property real viewport: Math.max(1, width - root.gutter)
        readonly property real extent: Math.max(viewport, measured + 8, columns * metrics.advanceWidth("M") + 8)
        readonly property real offset: position * extent
        orientation: Qt.Horizontal
        size: viewport / extent
        active: true
        policy: ScrollBar.AlwaysOn
        onSizeChanged: position = Math.min(position, 1 - size)
    }
    component DecisionButton: Controls.ActionButton {
        required property string decision
        property bool allFiles: false
        property string pressedVersion: ""
        icon.source: decision === "keep" ? Theme.icon("check") : ""
        font.pixelSize: Theme.fontSizeSm
        horizontalPadding: Theme.spaceMd
        // A write can refresh the selection between pointer press and release.
        onPressed: pressedVersion = root.review.decisionVersion(allFiles)
        onCanceled: pressedVersion = ""
        onClicked: {
            root.review.decide(decision, allFiles, pressedVersion)
            pressedVersion = ""
        }
    }
    Connections {
        target: root.lines
        function onModelAboutToBeReset() {
            selection.clear()
            oldScroll.measured = 0
            newScroll.measured = 0
        }
    }

    ColumnLayout {
        anchors.fill: parent
        spacing: 0
        RowLayout {
            Layout.fillWidth: true; Layout.margins: Theme.spaceSm
            spacing: Theme.spaceSm
            Controls.ActionButton {
                objectName: "changeReaderBack"
                text: "返回"; flat: true; Accessible.name: "返回工作台"
                ToolTip.visible: hovered; ToolTip.text: "返回工作台  ·  Esc"
                onClicked: root.closed()
            }
            Rectangle { implicitWidth: 1; implicitHeight: 20; color: Theme.border }
            Label {
                text: "代码变更"; color: Theme.text
                font.pixelSize: Theme.fontSizeLg; font.weight: Font.DemiBold
            }
            Label {
                objectName: "changeReaderScope"
                text: root.taskScope ? "任务累计变更" : !root.review.attempt ? "等待下一次尝试"
                      : (root.deliveryNode ? "历史交付" : "本轮") + " · 第 " + root.review.attempt + " 次尝试 · 只读"
                Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideRight
                font.pixelSize: Theme.fontSizeSm; color: Theme.secondary
            }
            Controls.ActionButton {
                objectName: "changeReaderCurrentTask"
                visible: !root.taskScope; text: "查看当前任务变更"
                onClicked: root.review.open("", 0)
            }
            Controls.ActionButton {
                objectName: "changeReaderFeedbackHistory"
                visible: root.taskScope && root.review.feedbackHistory.length > 0
                text: "修改记录"; flat: true; icon.source: Theme.icon("history")
                onClicked: feedback.showHistory()
            }
            Controls.ActionButton {
                objectName: "changeReaderToggleFiles"
                text: "文件 " + root.review.files.length
                icon.source: Theme.icon("sidebar"); checked: root.filesVisible; flat: true
                Accessible.name: (root.filesVisible ? "收起" : "展开") + "变更文件列表"
                onClicked: {
                    if (root.compact) root.narrowFiles = !root.narrowFiles
                    else root.wideFiles = !root.wideFiles
                }
            }
        }
        Flow {
            visible: root.taskScope && (root.review.files.length > 0 || root.review.undoPending)
            Layout.fillWidth: true; Layout.leftMargin: Theme.spaceLg; Layout.rightMargin: Theme.spaceLg
            Layout.bottomMargin: Theme.spaceSm
            spacing: Theme.spaceSm
            DecisionButton {
                objectName: "changeReaderKeepFile"; text: "保留此文件"
                decision: "keep"
                enabled: root.review.canKeep && root.hasSelection && !root.review.selectedKept
                         && !root.review.undoPending && !root.mission.busy
            }
            DecisionButton {
                objectName: "changeReaderUndoFile"; text: "撤销此文件"; danger: true
                decision: "undo"
                enabled: root.review.canUndo && root.hasSelection && !root.review.undoPending && !root.mission.busy
            }
            Rectangle { width: 1; height: Theme.controlHeight; color: Theme.border }
            DecisionButton {
                objectName: "changeReaderKeepAll"; text: "全部保留"
                decision: "keep"; allFiles: true
                enabled: root.review.canKeep && !root.review.undoPending && !root.mission.busy
                         && root.review.files.some(file => !file.kept)
            }
            DecisionButton {
                objectName: "changeReaderUndoAll"; text: root.review.undoPending ? "继续撤销" : "全部撤销"; danger: true
                decision: "undo"; allFiles: true
                enabled: root.review.canUndo && !root.mission.busy
            }
            Controls.ActionButton {
                objectName: "changeReaderRevise"
                text: "让 Agent 修改这里"
                icon.source: Theme.icon("edit"); font.pixelSize: Theme.fontSizeSm
                highlighted: enabled
                enabled: !!selection.code && !root.review.revising
                onClicked: feedback.edit(selection.first, selection.last, selection.code)
            }
            Label {
                visible: feedback.hasDraft && !feedback.visible
                text: selection.code ? "已保留修改要求" : "已保留要求，请在右侧重新选择代码"
                height: Theme.controlHeight; verticalAlignment: Text.AlignVCenter
                color: Theme.warning
            }
        }
        SelectionScopePanel {
            Layout.fillWidth: true
            mission: root.mission
            visible: root.taskScope && root.review.candidateStatus === "awaiting_scope"
        }
        RowLayout {
            id: reviewNotice
            readonly property bool refreshFailed: root.hasSelection && !!root.review.error
            visible: refreshFailed || (root.taskScope && (!!root.review.decisionError || root.waitingToUndo || !!root.candidateNotice))
            Layout.fillWidth: true; Layout.leftMargin: Theme.spaceSm; Layout.rightMargin: Theme.spaceSm
            Layout.bottomMargin: Theme.spaceSm
            Label {
                Layout.fillWidth: true; wrapMode: Text.Wrap; textFormat: Text.PlainText
                text: reviewNotice.refreshFailed ? "刷新失败，当前显示上次读取的版本。" + root.review.error
                      : [root.review.decisionError, root.candidateNotice, root.waitingToUndo ? "本轮执行结束后可撤销" : ""].filter(Boolean).join(" · ")
                color: reviewNotice.refreshFailed ? Theme.warning : root.review.decisionError ? Theme.danger : Theme.secondary
            }
            Controls.ActionButton {
                objectName: "changeReaderRevalidate"; text: "重新验证"
                visible: ["failed", "interrupted", "edit_failed"].indexOf(root.review.candidateStatus) >= 0
                enabled: root.review.canUndo && !root.mission.busy
                onClicked: root.review.revalidate()
            }
        }
        Rectangle { Layout.fillWidth: true; Layout.preferredHeight: 1; color: Theme.border }
        Item {
            id: body
            Layout.fillWidth: true; Layout.fillHeight: true
            Rectangle {
                id: sidebar
                readonly property int sideWidth: Math.min(260, Math.max(188, root.width * 0.21))
                z: 2; width: Math.min(parent.width, sideWidth); height: parent.height
                visible: root.filesVisible; color: Theme.sidebar
                ColumnLayout {
                    anchors.fill: parent; anchors.margins: Theme.spaceSm; spacing: Theme.spaceXs
                    Label {
                        text: "变更文件"; color: Theme.secondary; font.weight: Font.DemiBold; font.pixelSize: Theme.fontSizeSm
                        padding: Theme.spaceSm
                    }
                    ListView {
                        id: files
                        Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                        spacing: 2
                        model: ListModel {
                            readonly property var entries: root.review.files
                            onEntriesChanged: {
                                // The index is sorted by path. Insert and remove only the
                                // affected rows so other delegates retain keyboard focus.
                                const paths = new Set(entries.map(entry => entry.path))
                                for (let i = count - 1; i >= 0; --i)
                                    if (!paths.has(get(i).path)) remove(i)
                                for (let i = 0; i < entries.length; ++i) {
                                    const entry = entries[i]
                                    const row = { path: entry.path, kind: entry.change_type, kept: !!entry.kept }
                                    if (i < count && get(i).path === entry.path) set(i, row)
                                    else insert(i, row)
                                }
                            }
                        }
                        ScrollBar.vertical: Controls.AppScrollBar {}
                        delegate: Controls.AppItemDelegate {
                            id: file
                            required property string path
                            required property string kind
                            required property bool kept
                            objectName: "changeReaderFile"
                            width: files.width; height: Theme.controlHeight
                            checked: path === root.review.path
                            Accessible.name: (kind === "added" ? "新增 " : kind === "deleted" ? "删除 " : "修改 ") + path
                                + (root.taskScope && kept ? "，已保留" : "")
                            ToolTip.visible: hovered && name.truncated
                            ToolTip.text: path
                            contentItem: RowLayout {
                                spacing: Theme.spaceSm
                                Rectangle {
                                    implicitWidth: 20; implicitHeight: 20; radius: Theme.spaceXs
                                    color: file.kind === "added" ? Theme.successFill : file.kind === "deleted" ? Theme.dangerFill : Theme.raised
                                    Label {
                                        anchors.centerIn: parent
                                        text: file.kind === "added" ? "+" : file.kind === "deleted" ? "−" : "M"
                                        font.family: Theme.fontMono; font.weight: Font.DemiBold
                                        color: text === "+" ? Theme.success : text === "−" ? Theme.danger : Theme.warning
                                    }
                                }
                                Label {
                                    id: name
                                    text: file.path; textFormat: Text.PlainText; elide: Text.ElideMiddle
                                    Layout.fillWidth: true; Layout.minimumWidth: 0
                                    color: file.checked ? Theme.text : Theme.secondary
                                }
                                Label {
                                    visible: root.taskScope && file.kept
                                    text: "已保留"; color: Theme.success; font.pixelSize: Theme.fontSizeSm
                                }
                            }
                            onClicked: {
                                root.review.selectFile(path)
                                if (root.compact) root.narrowFiles = false
                            }
                        }
                    }
                }
                Rectangle { anchors.right: parent.right; width: 1; height: parent.height; color: Theme.border }
            }
            MouseArea {
                z: 1; anchors.fill: parent; visible: root.compact && root.filesVisible
                onClicked: root.narrowFiles = false
                Rectangle { anchors.fill: parent; color: Theme.shadow; opacity: 0.55 }
            }
            ColumnLayout {
                id: document
                anchors.fill: parent
                anchors.leftMargin: root.filesVisible && !root.compact ? sidebar.width : 0
                spacing: 0
                RowLayout {
                    Layout.fillWidth: true; Layout.margins: Theme.spaceSm; spacing: Theme.spaceSm
                    Controls.Glyph { name: "document"; tint: Theme.muted; size: 18 }
                    Label {
                        text: root.review.path || "文件"; textFormat: Text.PlainText; color: Theme.text
                        font.family: Theme.fontMono
                        Layout.fillWidth: true; Layout.minimumWidth: 0; elide: Text.ElideMiddle
                        ToolTip.text: text; ToolTip.visible: truncated && pathHover.hovered
                        HoverHandler { id: pathHover }
                    }
                    Label {
                        visible: root.taskScope && root.review.selectedKept
                        text: "已保留"; color: Theme.success
                    }
                    Label {
                        visible: root.changeStarts.length > 0
                        text: (root.changeIndex + 1) + " / " + root.changeStarts.length
                        color: Theme.muted; font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeSm
                    }
                    Controls.ActionButton {
                        objectName: "changeReaderPrevious"
                        text: root.width < 520 ? "↑" : "上一处"; Accessible.name: "上一处变化"
                        ToolTip.visible: hovered; ToolTip.text: "上一处变化  ·  Shift + F7"
                        enabled: root.changeIndex > 0; onClicked: root.jump(root.changeIndex - 1)
                    }
                    Controls.ActionButton {
                        objectName: "changeReaderNext"
                        text: root.width < 520 ? "↓" : "下一处"; Accessible.name: "下一处变化"
                        ToolTip.visible: hovered; ToolTip.text: "下一处变化  ·  F7"
                        enabled: root.changeIndex + 1 < root.changeStarts.length; onClicked: root.jump(root.changeIndex + 1)
                    }
                }
                Row {
                    id: columnTitles
                    visible: root.full; Layout.fillWidth: true; Layout.preferredHeight: Theme.controlHeight
                    component ColumnTitle: Rectangle {
                        id: header
                        required property string title
                        required property string stateText
                        required property string stateName
                        required property bool oldSide
                        width: columnTitles.width / 2; height: columnTitles.height; color: Theme.panel
                        Rectangle {
                            visible: !header.oldSide; width: 1; height: parent.height; color: Theme.border
                        }
                        RowLayout {
                            anchors.fill: parent; anchors.leftMargin: Theme.spaceMd; anchors.rightMargin: Theme.spaceSm
                            spacing: Theme.spaceSm
                            Label {
                                text: header.oldSide ? "−" : "+"
                                color: header.oldSide ? Theme.danger : Theme.success
                                font.family: Theme.fontMono; font.weight: Font.Bold; font.pixelSize: Theme.fontSizeLg
                            }
                            Label { text: header.title; color: Theme.text; font.weight: Font.DemiBold; font.pixelSize: Theme.fontSizeSm }
                            Label {
                                objectName: header.stateName; text: header.stateText; visible: !!text
                                color: Theme.muted; Layout.fillWidth: true; Layout.minimumWidth: 0
                                font.pixelSize: Theme.fontSizeSm; elide: Text.ElideRight
                            }
                            Item { Layout.fillWidth: !header.stateText }
                        }
                    }
                    ColumnTitle {
                        title: "旧文件"; oldSide: true; stateName: "changeReaderOldState"
                        stateText: root.review.changeType === "added" ? "此前不存在" : ""
                    }
                    ColumnTitle {
                        title: "新文件"; oldSide: false; stateName: "changeReaderNewState"
                        stateText: root.review.changeType === "added" && !root.lines.count ? "新增空文件"
                                   : root.review.changeType === "deleted" ? "文件已删除"
                                   : root.taskScope ? "拖选代码后可让 Agent 修改" : ""
                    }
                }
                Item {
                    Layout.fillWidth: true; Layout.fillHeight: true; Layout.minimumHeight: 0
                    Rectangle { anchors.fill: parent; color: Theme.input }
                    ListView {
                        id: rows
                        objectName: "changeReaderRows"
                        anchors.fill: parent; visible: root.full; clip: true
                        model: root.lines; reuseItems: true; boundsBehavior: Flickable.StopAtBounds
                        keyNavigationEnabled: false
                        ScrollBar.vertical: Controls.AppScrollBar { id: verticalBar }
                        delegate: CodeRow {}
                        component CodeRow: Row {
                            required property int index
                            required property int oldNumber
                            required property int newNumber
                            required property string oldText
                            required property string newText
                            required property bool oldChanged
                            required property bool newChanged
                            id: row
                            function columnAt(x) { return right.columnAt(x) }
                            readonly property bool jumpTarget: root.changeIndex >= 0 && index === root.changeStarts[root.changeIndex]
                            objectName: "changeReaderRow"; height: 23; width: rows.width
                            CodeCell {
                                objectName: "changeReaderOldCell"; oldSide: true
                                width: row.width / 2; height: row.height
                                lineNumber: row.oldNumber; code: row.oldText; changed: row.oldChanged
                                jumpTarget: row.jumpTarget
                                offset: oldScroll.offset
                            }
                            CodeCell {
                                id: right
                                objectName: "changeReaderNewCell"; oldSide: false
                                width: row.width / 2; height: row.height
                                lineNumber: row.newNumber; code: row.newText; changed: row.newChanged
                                jumpTarget: row.jumpTarget
                                offset: newScroll.offset
                            }
                        }
                    }
                    // One drag across the viewport, independent of delegate reuse.
                    // Only actual new-file rows can supply either endpoint.
                    MouseArea {
                        id: selection
                        visible: root.full && root.taskScope
                        x: rows.width / 2 + root.gutter
                        width: Math.max(0, rows.width - x - verticalBar.width)
                        height: rows.height
                        cursorShape: Qt.IBeamCursor
                        readonly property var empty: ({ line: 0, column: 0 })
                        property var anchor: empty
                        property var cursor: empty
                        property string code: ""
                        readonly property bool reverse: anchor.line > cursor.line
                                || (anchor.line === cursor.line && anchor.column > cursor.column)
                        readonly property var first: reverse ? cursor : anchor
                        readonly property var last: reverse ? anchor : cursor
                        function clear() {
                            code = ""
                            anchor = cursor = empty
                        }
                        function pointAt(x, y) {
                            const row = rows.itemAt(0, rows.contentY + Math.max(0, Math.min(height - 1, y))) as CodeRow
                            if (!row || !row.newNumber) return null
                            return { line: row.newNumber, column: row.columnAt(x) }
                        }
                        function extend() {
                            if (anchor.line) cursor = pointAt(mouseX, mouseY) || cursor
                        }
                        onPressed: mouse => {
                            clear()
                            anchor = cursor = pointAt(mouse.x, mouse.y) || empty
                        }
                        onPositionChanged: extend()
                        onReleased: {
                            if (!anchor.line) return
                            extend()
                            const text = root.lines.selectedText(first.line, first.column, last.line, last.column)
                            if (text.trim()) code = text
                            else clear()
                        }
                        onCanceled: clear()
                        Timer {
                            interval: 50; repeat: true
                            running: selection.pressed && !!selection.anchor.line
                                     && (selection.mouseY < 0 || selection.mouseY >= selection.height)
                            onTriggered: {
                                const bottom = rows.originY + Math.max(0, rows.contentHeight - rows.height)
                                const y = rows.contentY + (selection.mouseY < 0 ? -23 : 23)
                                rows.contentY = Math.max(rows.originY, Math.min(bottom, y))
                                selection.extend()
                            }
                        }
                    }
                    Rectangle {
                        visible: root.full; x: Math.floor(parent.width / 2); height: parent.height; width: 1; color: Theme.border
                    }
                    ColumnLayout {
                        anchors.fill: parent; anchors.margins: Theme.spaceMd; spacing: Theme.spaceSm
                        visible: root.historical
                        Label {
                            objectName: "changeReaderPatchReason"
                            Layout.fillWidth: true; wrapMode: Text.Wrap; color: Theme.warning
                            text: "此历史任务缺少文件全文快照。" + (root.review.patch ? "以下是已保存的补丁。" : "也没有已保存的补丁。")
                        }
                        ListView {
                            id: patch
                            objectName: "changeReaderPatch"
                            readonly property string text: root.review.patch
                            property real widest: 0
                            Layout.fillWidth: true; Layout.fillHeight: true; clip: true
                            model: root.historical && text ? text.split(/\r?\n/) : []
                            onTextChanged: { widest = 0; contentX = 0; positionViewAtBeginning() }
                            contentWidth: Math.max(width, widest)
                            flickableDirection: Flickable.AutoFlickIfNeeded
                            reuseItems: true
                            ScrollBar.vertical: Controls.AppScrollBar {}
                            ScrollBar.horizontal: Controls.AppScrollBar {}
                            delegate: Text {
                                required property string modelData
                                height: 23; text: modelData; textFormat: Text.PlainText
                                color: text.startsWith("+++") || text.startsWith("---") || text.startsWith("@@") ? Theme.info
                                     : text.startsWith("+") ? Theme.success : text.startsWith("-") ? Theme.danger : Theme.text
                                font.family: Theme.fontMono; font.pixelSize: Theme.fontSizeMd
                                onImplicitWidthChanged: patch.widest = Math.max(patch.widest, implicitWidth + 12)
                            }
                        }
                    }
                    Label {
                        anchors.centerIn: parent; width: Math.max(0, parent.width - 32)
                        visible: !root.historical && !root.full
                        horizontalAlignment: Text.AlignHCenter; wrapMode: Text.WrapAnywhere
                        color: root.review.error ? Theme.danger : Theme.secondary; textFormat: Text.PlainText
                        text: root.review.error || (root.review.loading ? "正在读取代码变更…"
                              : root.taskScope && root.review.emptyCandidate ? "无待交付改动" : "当前范围没有代码变更。")
                    }
                }
                Row {
                    id: scrolls
                    Layout.fillWidth: true; Layout.preferredHeight: 14
                    visible: root.full && (oldScroll.size < 1 || newScroll.size < 1)
                    CodeScroll { id: oldScroll; objectName: "changeReaderOldHorizontal"; width: scrolls.width / 2; height: 14; columns: root.lines.maxOldColumns }
                    CodeScroll { id: newScroll; objectName: "changeReaderNewHorizontal"; width: scrolls.width / 2; height: 14; columns: root.lines.maxNewColumns }
                }
            }
        }
    }
}
