import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import "../components" as Controls
import "../components/Theme.js" as Theme
import "WorkbenchUi.js" as W

ColumnLayout {
    id: root
    required property var mission
    property bool navMode: false
    property bool filtersExpanded: false
    readonly property bool filtered: !!mission.repositoryFilter || !!mission.statusFilter
    signal taskOpened()
    spacing: Theme.spaceSm

    function openTask(id) {
        root.mission.selectMission(id)
        root.taskOpened()
    }

    Component.onCompleted: {
        if (!mission.historyLoaded && !mission.historyLoading) mission.refreshMissions()
    }

    RowLayout {
        Layout.fillWidth: true
        spacing: Theme.spaceXs
        Controls.Glyph {
            visible: root.navMode
            name: "history"; size: 17; tint: Theme.muted
        }
        Label {
            text: "任务历史"
            Layout.fillWidth: true
            Layout.leftMargin: Theme.spaceXs
            font.weight: Font.DemiBold
            color: Theme.text
        }
        Controls.ActionButton {
            id: toggleFilters
            objectName: "missionHistoryFiltersToggle"
            text: root.filtered ? "筛选中" : "筛选"
            icon.source: Theme.icon(root.filtersExpanded ? "chevron-down" : "chevron-right")
            icon.width: 14; icon.height: 14
            font.pixelSize: Theme.fontSizeSm
            Accessible.name: "筛选历史或按任务 ID 打开"
            Accessible.checkable: true
            Accessible.checked: root.filtersExpanded
            visible: root.navMode
            checked: root.filtersExpanded || root.filtered
            flat: true; Layout.preferredHeight: 32; horizontalPadding: Theme.spaceXs
            onClicked: {
                root.filtersExpanded = !root.filtersExpanded
                if (root.filtersExpanded) taskIdInput.forceActiveFocus(Qt.TabFocusReason)
            }
        }
        Controls.ActionButton {
            objectName: "missionHistoryRefresh"
            text: "刷新"
            icon.source: Theme.icon("refresh")
            display: AbstractButton.IconOnly
            Accessible.name: "刷新任务历史"
            flat: root.navMode; Layout.preferredWidth: 32; Layout.preferredHeight: 32
            horizontalPadding: 0
            enabled: !root.mission.historyLoading
            onClicked: root.mission.refreshMissions()
        }
    }
    ColumnLayout {
        Layout.fillWidth: true
        spacing: Theme.spaceSm
        visible: !root.navMode || root.filtersExpanded
        Keys.onEscapePressed: function(event) {
            event.accepted = root.navMode
            if (!root.navMode) return
            root.filtersExpanded = false
            toggleFilters.forceActiveFocus(Qt.BacktabFocusReason)
        }
        RowLayout {
            Layout.fillWidth: true
            Controls.AppTextField {
                id: taskIdInput; objectName: "missionIdInput"
                Layout.fillWidth: true; Layout.minimumWidth: 0
                placeholderText: "输入任务 ID"
                Accessible.name: "任务 ID"
                onAccepted: if (text.trim()) root.openTask(text.trim())
            }
            Controls.ActionButton {
                objectName: "missionOpenById"
                text: "打开"; implicitWidth: 46; horizontalPadding: 4
                enabled: !!taskIdInput.text.trim()
                onClicked: root.openTask(taskIdInput.text.trim())
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Controls.AppTextField {
                id: repositoryFilterInput; objectName: "missionRepositoryFilter"
                Layout.fillWidth: true; Layout.minimumWidth: 0
                placeholderText: "按仓库路径筛选"
                Accessible.name: "按仓库路径筛选"
                text: root.mission.repositoryFilter
                onAccepted: root.mission.repositoryFilter = text
            }
            Controls.ActionButton {
                objectName: "missionApplyRepositoryFilter"
                readonly property bool applied: !!root.mission.repositoryFilter
                    && repositoryFilterInput.text.trim() === root.mission.repositoryFilter
                text: applied ? "清除" : "筛选"; implicitWidth: 46; horizontalPadding: 4
                Accessible.name: applied ? "清除仓库路径筛选" : "按仓库路径筛选"
                onClicked: root.mission.repositoryFilter = applied ? "" : repositoryFilterInput.text
            }
        }
        Controls.AppComboBox {
            id: statusFilterInput; objectName: "missionStatusFilter"; Layout.fillWidth: true
            property var values: ["", "pending", "ready", "running", "awaiting_human", "interrupted", "retryable", "succeeded", "failed", "cancelled", "skipped"]
            model: ["全部状态", "待执行", "已就绪", "执行中", "等待确认", "已中断", "可重试", "已成功", "失败", "已取消", "已跳过"]
            Accessible.name: "按任务状态筛选"
            currentIndex: Math.max(0, values.indexOf(root.mission.statusFilter))
            onActivated: root.mission.statusFilter = values[currentIndex]
        }
    }
    Label {
        objectName: "missionHistoryError"; visible: !!root.mission.historyError
        text: root.mission.historyError; color: Theme.danger; textFormat: Text.PlainText
        Layout.fillWidth: true; wrapMode: Text.WrapAnywhere
    }
    Label {
        objectName: "missionHistoryStatus"
        color: root.navMode ? Theme.muted : Theme.secondary
        Layout.fillWidth: true; wrapMode: Text.Wrap
        font.pixelSize: Theme.fontSizeSm
        Layout.leftMargin: Theme.spaceSm
        visible: !root.navMode || root.filtersExpanded || root.mission.historyLoading || !root.mission.missions.count
        text: root.mission.historyLoading ? "正在读取任务历史…"
            : root.mission.missions.count ? "已显示 " + root.mission.missions.count + " / " + root.mission.historyTotal + " 个任务"
            : root.mission.historyError ? "读取失败，请刷新重试。"
            : root.filtered ? "没有匹配的任务" : "暂无任务历史"
    }
    ListView {
        id: taskList; objectName: "missionTaskList"
        Layout.fillWidth: true
        Layout.fillHeight: root.navMode
        Layout.minimumHeight: 0
        Layout.preferredHeight: root.navMode ? 160 : Math.min(260, Math.max(100, contentHeight + Theme.spaceSm))
        clip: true; model: root.mission.missions; spacing: Theme.spaceXs
        boundsBehavior: Flickable.StopAtBounds
        delegate: ColumnLayout {
            id: taskEntry
            required property var record
            required property int index
            property string taskId: record.taskId
            readonly property string repository: record.repositoryPath || ""
            width: taskList.width; spacing: Theme.spaceXs
            Controls.ActionButton {
                id: selectTask
                objectName: "missionTaskRow"
                property string taskId: taskEntry.taskId
                Layout.fillWidth: true
                implicitHeight: Math.max(Theme.controlHeight, contentItem.implicitHeight + 2 * Theme.spaceMd)
                checked: taskEntry.record.taskId === root.mission.taskId
                Accessible.name: "选择任务：" + (taskEntry.record.request || taskEntry.record.taskId) + "，" + W.label(taskEntry.record.status)
                Accessible.description: taskEntry.repository
                Accessible.selected: checked
                ToolTip.visible: hovered && !!taskEntry.repository && taskMetadata.truncated
                ToolTip.text: taskEntry.repository
                flat: root.navMode
                horizontalPadding: Theme.spaceSm
                verticalPadding: Theme.spaceMd
                onVisualFocusChanged: if (visualFocus) taskList.positionViewAtIndex(taskEntry.index, ListView.Contain)
                onClicked: root.openTask(taskEntry.taskId)
                contentItem: ColumnLayout {
                    spacing: Theme.spaceSm
                    Label {
                        id: taskSummary
                        objectName: "missionTaskPreview"
                        Layout.fillWidth: true; Layout.minimumWidth: 0
                        text: taskEntry.record.request || taskEntry.record.taskId
                        wrapMode: Text.WrapAnywhere; maximumLineCount: 2; elide: Text.ElideRight
                        textFormat: Text.PlainText; font.weight: Font.Medium; color: Theme.text
                    }
                    RowLayout {
                        Layout.fillWidth: true; spacing: Theme.spaceSm
                        Rectangle {
                            implicitWidth: 6; implicitHeight: 6; radius: 3
                            color: W.color(taskEntry.record.status)
                        }
                        Label {
                            text: W.label(taskEntry.record.status)
                            color: W.color(taskEntry.record.status); font.pixelSize: Theme.fontSizeSm
                        }
                        Label {
                            id: taskMetadata
                            objectName: "missionTaskMetadataPreview"
                            Layout.fillWidth: true; Layout.minimumWidth: 0
                            text: taskEntry.repository
                            textFormat: Text.PlainText; elide: Text.ElideMiddle
                            horizontalAlignment: Text.AlignRight
                            color: selectTask.checked ? Theme.secondary : Theme.muted
                            font.pixelSize: Theme.fontSizeSm
                        }
                    }
                }
            }
            Controls.LongText {
                objectName: "missionTaskFull"
                visible: (!root.navMode || selectTask.checked) && (taskSummary.truncated || taskMetadata.truncated
                    || (taskEntry.record.request || "").length > 60 || (taskEntry.record.repositoryPath || "").length > 30)
                Layout.fillWidth: true; title: "任务标题、状态和路径"
                text: "任务：" + (taskEntry.record.request || taskEntry.record.taskId)
                    + "\n状态：" + W.label(taskEntry.record.status)
                    + "\n仓库：" + (taskEntry.record.repositoryPath || "—")
                    + "\n任务 ID：" + taskEntry.record.taskId
                monospace: false; maximumHeight: 180
            }
        }
        ScrollBar.vertical: Controls.AppScrollBar {}
    }
    Controls.ActionButton {
        objectName: "missionHistoryLoadMore"; text: root.mission.historyLoading ? "读取中…" : "加载更多"
        visible: root.mission.historyHasMore; enabled: !root.mission.historyLoading
        Layout.fillWidth: true; onClicked: root.mission.loadMoreMissions()
    }
}
