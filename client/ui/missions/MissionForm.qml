import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs
import "../components" as Controls
import "../components/Theme.js" as Theme

Rectangle {
    id: root
    objectName: "missionTaskCenter"
    required property var mission
    property var mcp: null
    property var rag: null
    property bool composerMode: false
    property bool advancedExpanded: false
    readonly property bool compact: height < 630
    readonly property string draftRepositoryPath: repositoryInput.text.trim()
    readonly property string draftTaskType: ["auto", "bug_fix", "feature"][kind.currentIndex] || "auto"
    readonly property bool hasCmakePreset: mission.creationReady && mission.creationPreview.build?.source === "preset"
    readonly property var initialization: mission.creationReady ? mission.creationPreview.initialization || null : null
    readonly property bool requiresInitialization: !!initialization && initialization.operations.length > 0
    readonly property var preservedFiles: initialization ? initialization.preserved_files : []
    function baselineSummary() {
        if (!mission.creationReady) return "请预览项目目录，核对基线、文件和构建配置。"
        var baseline = "实际基线：HEAD " + mission.creationPreview.base_commit
        var selected = baselinePaths.length ? " + " + baselinePaths.length + " 个选定文件" : "（不纳入未提交改动）"
        if (!initialization) return baseline + selected
        var branch = initialization.original_branch || (initialization.kind === "directory" ? "无" : "分离的 HEAD")
        var files = preservedFiles.length > 8 ? preservedFiles.length + " 个（见完整清单）" : preservedFiles.join("、") || "无"
        var actions = initialization.operations.map(function(action) {
            return action === "git_init" ? "创建 Git 仓库" : "创建首个空提交，保留暂存内容"
        }).join("，然后")
        var lines = ["目标目录：" + initialization.target_path, "原分支：" + branch,
                     "保留文件：" + files, "初始化操作：" + (actions || "无需初始化")]
        if (!actions) lines.push(initialization.kind === "existing" ? baseline + selected : baseline)
        return lines.join("\n")
    }
    property bool formReady: false
    property string committedRepositoryPath: ""
    property var ragOverride: null
    property var selectedMcpIds: []
    property bool submittedDraft: false
    property string selectedContext: ""
    property var baselinePaths: []
    property string cmakeSourceDir: ""
    readonly property var cmakeSourceCandidates: Array.from(mission.cmakeSourceCandidates)
    function updateRecommendations() {
        if (!formReady) return
        if (visible)
            mission.updateSkillContext(requestInput.text.trim(), draftTaskType, draftRepositoryPath,
                                       hasCmakePreset ? ["cmake"] : [])
        else
            mission.resetSkillContext()
    }
    onVisibleChanged: updateRecommendations()
    onDraftRepositoryPathChanged: updateRecommendations()
    onDraftTaskTypeChanged: updateRecommendations()
    onHasCmakePresetChanged: updateRecommendations()
    function draftForm() {
        var result = {
            request: requestInput.text.trim(),
            repositoryPath: draftRepositoryPath,
            baseRef: "HEAD",
            baselinePaths: baselinePaths,
            baselineConfirmed: baselineConfirmation.checked,
            initializationConfirmed: requiresInitialization && initializationConfirmation.checked,
            taskType: draftTaskType,
            mcpServerIds: selectedMcpIds,
            useRag: useRag.checked
        }
        if (cmakeSourceDir) result.cmakeSourceDir = cmakeSourceDir
        if (presetSelection.checked) {
            if (configurePreset.text.trim()) result.configurePreset = configurePreset.text.trim()
            if (buildPreset.text.trim()) result.buildPreset = buildPreset.text.trim()
            if (testPreset.text.trim()) result.testPreset = testPreset.text.trim()
        }
        return result
    }
    function submitMission() {
        root.submittedDraft = true
        root.mission.submitDraft(draftForm())
    }
    Connections {
        target: root.mission
        function onBaseUrlChanged() { root.updateRecommendations() }
        function onCreationChanged() {
            if (baselineConfirmation && !root.mission.creationReady) baselineConfirmation.checked = false
            if (initializationConfirmation && !root.mission.creationReady) initializationConfirmation.checked = false
            if (root.mission.creationReady && root.mission.previewCmakeSourceDir)
                root.cmakeSourceDir = root.mission.previewCmakeSourceDir
            if (root.visible && root.composerMode && (root.mission.creationReady || root.mission.creationError))
                Qt.callLater(sidebarScroll.reveal, reviewSection)
        }
        function onMissionCreated() { if (root.submittedDraft) root.resetDraftTools() }
    }
    Connections {
        target: root.mcp
        function onMissionChoicesChanged() { if (root.mcp.missionLoading || !root.mcp.missionChoices.length) root.selectedMcpIds = [] }
    }
    color: composerMode ? Theme.background : Theme.sidebar
    border.color: Theme.border
    border.width: composerMode ? 0 : 1
    implicitWidth: 244
    Component.onCompleted: {
        formReady = true
        updateRecommendations()
        if (mcp) mcp.refreshMissionChoices()
    }
    function resetBaseline() {
        baselinePaths = []
        cmakeSourceDir = ""
        mission.invalidateCreationPreview(true)
    }
    function chooseCmakeSource(path) {
        if (cmakeSourceDir === path) return
        cmakeSourceDir = path
        mission.invalidateCreationPreview()
    }
    function resetDraftTools() {
        selectedMcpIds = []
        ragOverride = null
        submittedDraft = false
    }
    function commitRepository(path) {
        if (committedRepositoryPath && committedRepositoryPath !== path) resetDraftTools()
        committedRepositoryPath = path
    }
    function fillDraft(request, repository, source) {
        resetDraftTools()
        mission.resetSkillContext()
        committedRepositoryPath = repository.trim()
        requestInput.text = request
        selectedContext = source
        if (repositoryInput.text === repository) resetBaseline()
        else repositoryInput.text = repository
        updateRecommendations()
    }
    FolderDialog {
        id: folder; title: "选择项目目录"; options: FolderDialog.DontUseNativeDialog
        onAccepted: {
            repositoryInput.text = root.mission.localPath(selectedFolder)
            root.commitRepository(repositoryInput.text.trim())
        }
    }
    component FieldLabel: RowLayout {
        id: field
        required property string glyph
        required property string caption
        spacing: Theme.spaceSm
        Layout.fillWidth: true
        Controls.Glyph { name: field.glyph; tint: Theme.accent; size: 17 }
        Label {
            text: field.caption
            color: Theme.text; font.weight: Font.DemiBold
            Layout.fillWidth: true
        }
    }
    component Step: RowLayout {
        id: step
        required property int number
        required property string label
        required property bool current
        spacing: Theme.spaceSm
        Rectangle {
            implicitWidth: 22; implicitHeight: 22; radius: width / 2
            color: step.current ? Theme.accentSubtle : Theme.panel
            border.color: step.current ? Theme.accentBorder : Theme.border
            Label {
                anchors.centerIn: parent
                text: step.number
                font.pixelSize: Theme.fontSizeSm; font.weight: Font.DemiBold
                color: step.current ? Theme.accent : Theme.muted
            }
        }
        Label {
            text: step.label
            color: step.current ? Theme.accent : Theme.muted
            font.pixelSize: Theme.fontSizeSm
            font.weight: step.current ? Font.DemiBold : Font.Normal
        }
    }
    Controls.AppScrollView {
        id: sidebarScroll
        objectName: "missionTaskCenterScroll"
        anchors.fill: parent
        clip: true
        contentWidth: availableWidth
        contentHeight: sidebarLayout.y + sidebarLayout.height + Theme.spaceXl

        // The outer form may scroll independently of the goal editor.
        function reveal(item) {
            if (!item || !item.visible) return
            let ancestor = item.parent
            while (ancestor && ancestor !== sidebarLayout) ancestor = ancestor.parent
            if (!ancestor) return
            const y = item.mapToItem(contentItem, 0, 0).y
            const bottom = y + Math.min(item.height, availableHeight - 2 * Theme.spaceLg)
            if (y < Theme.spaceLg || bottom > availableHeight - Theme.spaceLg) {
                const delta = y < Theme.spaceLg ? y - Theme.spaceLg : bottom - availableHeight + Theme.spaceLg
                contentItem.contentY = Math.max(0, Math.min(contentHeight - availableHeight, contentItem.contentY + delta))
            }
        }
        Connections {
            target: root.Window.window
            enabled: root.visible
            function onActiveFocusItemChanged() {
                const focused = root.Window.window?.activeFocusItem
                if (focused && (focused.focusReason === Qt.TabFocusReason || focused.focusReason === Qt.BacktabFocusReason))
                    sidebarScroll.reveal(focused === requestInput ? goalViewport : focused)
            }
        }

        ColumnLayout {
            id: sidebarLayout
            readonly property int margin: root.composerMode ? Theme.spaceXl : Theme.spaceMd
            width: Math.min(root.composerMode ? 764 : sidebarScroll.availableWidth, Math.max(0, sidebarScroll.availableWidth - 2 * margin))
            x: Math.round((sidebarScroll.width - width) / 2)
            y: root.composerMode ? Math.round(Math.min(88, Math.max(margin, (root.height - 510) * 0.32))) : margin
            spacing: root.composerMode ? Theme.spaceLg : Theme.spaceSm

            RowLayout {
                Layout.fillWidth: true
                spacing: Theme.spaceMd
                ColumnLayout {
                    Layout.fillWidth: true; Layout.minimumWidth: 0
                    spacing: Theme.spaceSm
                    Label {
                        text: root.composerMode ? "新建任务" : "任务中心"
                        color: Theme.text
                        font.pixelSize: root.composerMode ? 26 : Theme.fontSizeLg
                        font.weight: Font.DemiBold
                    }
                    Label {
                        visible: root.composerMode
                        Layout.fillWidth: true; Layout.minimumWidth: 0
                        text: root.mission.creationReady ? "核对下方基线、构建配置和初始化操作，再创建任务。"
                            : "选择已有工程或新项目目录，先预览基线和初始化操作。"
                        color: Theme.secondary
                        wrapMode: Text.WrapAnywhere
                    }
                }
                RowLayout {
                    visible: root.composerMode && sidebarLayout.width > 640
                    spacing: Theme.spaceSm
                    Step { number: 1; label: "任务设置"; current: !root.mission.creationReady }
                    Rectangle { implicitWidth: 28; implicitHeight: 1; color: Theme.controlEdge }
                    Step { number: 2; label: "基线确认"; current: root.mission.creationReady }
                }
            }
            Label {
                id: contextPreview
                objectName: "missionContextPreview"
                visible: !root.composerMode || !!root.selectedContext
                text: root.selectedContext || "创建任务时将使用下方目标与项目目录。"
                color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere
                maximumLineCount: 3; elide: Text.ElideRight; textFormat: Text.PlainText
                font.pixelSize: Theme.fontSizeSm
            }
            Controls.LongText {
                objectName: "missionContextFull"
                visible: !!root.selectedContext && (contextPreview.truncated || root.selectedContext.length > 100)
                Layout.fillWidth: true; title: "来源上下文"; text: root.selectedContext
                monospace: false; maximumHeight: 170
            }
            Rectangle {
                id: draftCard
                Layout.fillWidth: true
                implicitHeight: draftFields.implicitHeight + 2 * inset
                readonly property int inset: root.composerMode ? (root.compact ? Theme.spaceLg : Theme.spaceXl) : 0
                radius: Theme.radiusLg
                color: root.composerMode ? Theme.panel : "transparent"
                border.width: root.composerMode ? 1 : 0
                border.color: Theme.hairline

                ColumnLayout {
                    id: draftFields
                    anchors.fill: parent; anchors.margins: draftCard.inset
                    spacing: Theme.spaceSm

                    FieldLabel {
                        visible: root.composerMode
                        glyph: "edit"; caption: "任务目标"
                    }
                    Controls.AppScrollView {
                        id: goalViewport
                        objectName: "missionRequestScroll"
                        Layout.fillWidth: true
                        Layout.preferredHeight: root.composerMode ? Math.round(Math.min(160, Math.max(100, root.height * 0.18))) : 94
                        rightPadding: 0
                        clip: true; contentWidth: availableWidth
                        Controls.AppTextArea {
                            id: requestInput; objectName: "missionRequestInput"
                            wrapMode: TextEdit.WrapAnywhere; textFormat: TextEdit.PlainText
                            placeholderText: "描述要修复的问题或新增的功能，以及如何验证结果…"
                            Accessible.name: "任务目标"
                            onTextChanged: root.updateRecommendations()
                            font.pixelSize: root.composerMode ? 15 : Theme.fontSizeMd
                            topPadding: Theme.spaceMd
                            bottomPadding: Theme.spaceMd
                            rightPadding: Theme.spaceLg
                        }
                    }
                    FieldLabel {
                        visible: root.composerMode
                        Layout.topMargin: root.compact ? Theme.spaceSm : Theme.spaceMd
                        glyph: "folder"; caption: "项目目录"
                    }
                    GridLayout {
                        Layout.fillWidth: true
                        columns: root.composerMode ? 2 : 1
                        columnSpacing: Theme.spaceSm; rowSpacing: Theme.spaceSm
                        Controls.AppTextField {
                            id: repositoryInput; objectName: "missionRepositoryInput"
                            Layout.fillWidth: true; Layout.minimumWidth: 0
                            placeholderText: "工程、空目录或起步仓库的绝对路径"
                            Accessible.name: "项目目录"
                            onTextChanged: {
                                root.resetBaseline()
                                if (!activeFocus) root.commitRepository(text.trim())
                            }
                            onEditingFinished: root.commitRepository(text.trim())
                        }
                        Controls.ActionButton {
                            objectName: "missionBrowseRepository"
                            text: "选择目录"; Layout.fillWidth: !root.composerMode
                            horizontalPadding: Theme.spaceLg
                            onClicked: folder.open()
                        }
                    }
                    FieldLabel {
                        Layout.topMargin: root.compact ? Theme.spaceSm : Theme.spaceMd
                        glyph: "flow"; caption: "CMake 源目录"
                    }
                    Controls.AppComboBox {
                        id: sourceDirectory; objectName: "missionCmakeSourceDir"
                        Layout.fillWidth: true; Layout.minimumWidth: 0; Accessible.name: "CMake 源目录"
                        model: ["自动识别"].concat(root.cmakeSourceCandidates)
                        currentIndex: root.cmakeSourceCandidates.indexOf(root.cmakeSourceDir) + 1
                        displayText: root.cmakeSourceDir || (root.cmakeSourceCandidates.length > 1
                                ? "请选择包含 CMakeLists.txt 的目录" : "预览时自动识别")
                        onActivated: function(index) { root.chooseCmakeSource(index ? root.cmakeSourceCandidates[index - 1] : "") }
                    }
                }
            }
            Controls.LongText {
                objectName: "missionRepositoryInputFull"
                visible: root.composerMode
                    ? repositoryInput.contentWidth > repositoryInput.width - repositoryInput.leftPadding - repositoryInput.rightPadding
                    : repositoryInput.text.length > 30
                Layout.fillWidth: true; title: "完整仓库路径"; text: repositoryInput.text
                maximumHeight: 150
            }
            Label {
                objectName: "missionSkillRecommendationNotice"
                visible: root.mission.recommendationsLoading || !!root.mission.recommendationError
                Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                color: root.mission.recommendationError ? Theme.warning : Theme.secondary
                text: root.mission.recommendationError || "正在匹配技能…"
            }
            Label {
                visible: root.mission.skillRecommendations.length > 0
                text: "推荐技能（最多选 " + root.mission.maxSelectedSkills + " 项）"; color: Theme.text; font.weight: Font.DemiBold
                Layout.fillWidth: true
            }
            Repeater {
                model: root.mission.skillRecommendations
                delegate: Rectangle {
                    id: skillCard
                    required property var modelData
                    property bool expanded: false
                    Layout.fillWidth: true; implicitHeight: skillFields.implicitHeight + 2 * Theme.spaceSm
                    radius: Theme.radiusMd
                    color: skillChoice.checked ? Theme.accentSubtle : Theme.panel
                    border.color: skillChoice.checked ? Theme.accentBorder : Theme.hairline
                    ColumnLayout {
                        id: skillFields
                        anchors.fill: parent; anchors.margins: Theme.spaceSm; spacing: Theme.spaceXs
                        RowLayout {
                            Layout.fillWidth: true
                            Controls.AppCheckBox {
                                id: skillChoice; objectName: "missionSkillChoice"
                                readonly property string skillId: skillCard.modelData.skill_id
                                Layout.fillWidth: true; Layout.minimumWidth: 0
                                text: skillCard.modelData.name + " · v" + skillCard.modelData.version
                                checked: root.mission.selectedSkillIds.indexOf(skillId) >= 0
                                enabled: !root.mission.busy && (checked || root.mission.selectedSkillIds.length < root.mission.maxSelectedSkills)
                                onToggled: root.mission.setSkillSelected(skillId, checked)
                            }
                            Controls.ActionButton {
                                objectName: "missionSkillSummaryToggle"
                                text: skillCard.expanded ? "收起摘要" : "查看摘要"; flat: true; checked: skillCard.expanded
                                Accessible.name: text + " · " + skillCard.modelData.name
                                onClicked: skillCard.expanded = !skillCard.expanded
                            }
                        }
                        Label {
                            objectName: "missionSkillReasons"; Layout.fillWidth: true
                            text: skillCard.modelData.reasons.join("、"); color: Theme.secondary
                            textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere
                        }
                        Label {
                            objectName: "missionSkillSummary"; Layout.fillWidth: true
                            text: skillCard.modelData.summary; visible: skillCard.expanded
                            textFormat: Text.PlainText; wrapMode: Text.WrapAnywhere; color: Theme.text
                        }
                    }
                }
            }
            GridLayout {
                id: creationGrid
                readonly property bool actionsInHeader: root.composerMode && !root.advancedExpanded
                    && !root.mission.creationReady && !root.mission.creationError && !root.baselinePaths.length
                    && !(root.mission.creationPreview.changed_files || []).length
                Layout.fillWidth: true
                columns: 2
                rowSpacing: Theme.spaceSm
                columnSpacing: Theme.spaceSm

                Controls.ActionButton {
                    objectName: "missionAdvancedToggle"
                    Layout.row: 0; Layout.column: 0; Layout.alignment: Qt.AlignLeft
                    visible: root.composerMode
                    text: root.advancedExpanded ? "收起高级选项" : "高级选项"
                    icon.source: Theme.icon(root.advancedExpanded ? "chevron-down" : "chevron-right")
                    Accessible.checkable: true
                    checked: root.advancedExpanded
                    Accessible.checked: root.advancedExpanded
                    flat: true; horizontalPadding: Theme.spaceSm
                    onClicked: {
                        root.advancedExpanded = !root.advancedExpanded
                        if (root.advancedExpanded) Qt.callLater(sidebarScroll.reveal, kind)
                    }
                }
                ColumnLayout {
                    Layout.row: 1; Layout.column: 0; Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: !root.composerMode || root.advancedExpanded
                    spacing: Theme.spaceSm
                    Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: Theme.hairline }
                    Label {
                        visible: root.composerMode
                        text: "任务类型"; color: Theme.secondary; font.pixelSize: Theme.fontSizeSm
                    }
                    Controls.AppComboBox {
                        id: kind; objectName: "missionTaskType"; Layout.fillWidth: true; model: ["自动判断", "修复缺陷", "实现功能"]; Accessible.name: "任务类型"
                    }
                    Controls.AppCheckBox {
                        id: useRag; objectName: "missionUseRag"; text: "本次任务使用代码索引（RAG）"
                        Layout.fillWidth: true
                        checked: root.ragOverride === null ? !!root.rag && root.rag.useForTasks : root.ragOverride
                        onToggled: root.ragOverride = checked
                    }
                    Label {
                        text: "索引不可用时，任务会自动使用文件检索。"
                        color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                        font.pixelSize: Theme.fontSizeSm
                    }
                    Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: Theme.hairline }
                    RowLayout {
                        Layout.fillWidth: true
                        Label { text: "本次 MCP 只读工具"; color: Theme.secondary; Layout.fillWidth: true }
                        Controls.ActionButton {
                            objectName: "missionMcpRefresh"; text: "刷新"; icon.source: Theme.icon("refresh"); flat: true
                            enabled: !!root.mcp && !root.mcp.missionLoading
                            onClicked: root.mcp.refreshMissionChoices()
                        }
                    }
                    Label {
                        objectName: "missionMcpAvailability"; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                        text: !root.mcp ? "MCP 控制器不可用，仍可使用文件检索。"
                            : root.mcp.missionLoading ? "正在读取已保存的工具配置…"
                            : root.mcp.missionError || (!root.mcp.missionChoices.length ? "没有已配置的兼容任务只读工具。" : "仅本次勾选的服务可被 Analyst 使用，最多 4 个。")
                        color: root.mcp && root.mcp.missionError ? Theme.warning : Theme.secondary
                        font.pixelSize: Theme.fontSizeSm
                    }
                    Repeater {
                        model: root.mcp ? root.mcp.missionChoices : []
                        delegate: Controls.AppCheckBox {
                            id: mcpChoice; objectName: "missionMcpChoice"; required property var modelData
                            property string serverId: modelData.server_id
                            Layout.fillWidth: true; text: modelData.name + " · " + modelData.tools.join("、")
                            checked: root.selectedMcpIds.indexOf(serverId) >= 0
                            enabled: !root.mcp.missionLoading && (checked || root.selectedMcpIds.length < 4)
                            onToggled: {
                                var ids = root.selectedMcpIds.slice()
                                if (checked) ids.push(serverId)
                                else ids = ids.filter(function(id) { return id !== mcpChoice.serverId })
                                root.selectedMcpIds = ids
                            }
                        }
                    }
                    Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: Theme.hairline }
                    Controls.AppCheckBox {
                        id: presetSelection; objectName: "missionUsePresets"; text: "选择 CMake presets"
                        onToggled: root.mission.invalidateCreationPreview()
                    }
                    Controls.AppTextField {
                        id: configurePreset; objectName: "missionConfigurePreset"; Layout.fillWidth: true; visible: presetSelection.checked
                        placeholderText: "configure preset 名称"; onTextChanged: root.mission.invalidateCreationPreview()
                    }
                    Controls.AppTextField {
                        id: buildPreset; objectName: "missionBuildPreset"; Layout.fillWidth: true; visible: presetSelection.checked
                        placeholderText: "build preset 名称"; onTextChanged: root.mission.invalidateCreationPreview()
                    }
                    Controls.AppTextField {
                        id: testPreset; objectName: "missionTestPreset"; Layout.fillWidth: true; visible: presetSelection.checked
                        placeholderText: "test preset 名称"; onTextChanged: root.mission.invalidateCreationPreview()
                    }
                    Label {
                        visible: presetSelection.checked; Layout.fillWidth: true; color: Theme.secondary; wrapMode: Text.WrapAnywhere
                        text: "预设原 binaryDir 会替换为任务受控构建目录；预览会检查其余受支持字段的语义。"
                        textFormat: Text.PlainText
                    }
                }
                ColumnLayout {
                    id: reviewSection
                    Layout.row: 2; Layout.column: 0; Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: !root.composerMode || root.mission.creationReady || !!root.mission.creationError
                        || (root.mission.creationPreview.changed_files || []).length > 0 || root.baselinePaths.length > 0
                    spacing: Theme.spaceSm
                    Rectangle { Layout.fillWidth: true; implicitHeight: 1; color: Theme.hairline }
                    FieldLabel {
                        visible: root.composerMode
                        glyph: "document"; caption: "任务基线"
                        Layout.topMargin: Theme.spaceSm
                    }
                    Label {
                        objectName: "missionBaselineSummary"; Layout.fillWidth: true; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                        visible: !root.composerMode || root.mission.creationReady
                        color: Theme.secondary
                        text: root.baselineSummary()
                    }
                    Controls.LongText {
                        objectName: "missionPreservedFiles"; visible: root.preservedFiles.length > 8
                        Layout.fillWidth: true; title: "保留文件完整清单"; text: root.preservedFiles.join("\n")
                        maximumHeight: 180
                    }
                    Label {
                        objectName: "missionBuildPresetError"
                        readonly property var build: root.mission.creationPreview.build || ({})
                        visible: root.mission.creationReady && build.source === "unresolved"
                        Layout.fillWidth: true; color: Theme.warning; wrapMode: Text.WrapAnywhere; textFormat: Text.PlainText
                        text: visible ? (build.error.path + "：" + build.error.message
                            + "\n创建任务后，可在基线失败详情中发起构建配置修复。") : ""
                    }
                    Label {
                        objectName: "missionInitializationWarning"
                        visible: root.requiresInitialization
                        Layout.fillWidth: true; color: Theme.warning; wrapMode: Text.WrapAnywhere
                        text: "确认初始化并创建任务后，即使取消后续编码，目标目录中的初始提交仍会保留。"
                    }
                    Controls.AppCheckBox {
                        id: initializationConfirmation; objectName: "missionInitializationConfirmation"
                        text: "我确认在上述目录执行初始化"
                        Layout.fillWidth: true; Layout.minimumWidth: 0
                        visible: root.requiresInitialization; enabled: !root.mission.busy
                    }
                    Controls.ActionButton {
                        objectName: "missionCancelPreviewButton"
                        text: "取消预览"; flat: true
                        visible: root.mission.creationReady; enabled: !root.mission.busy
                        onClicked: root.mission.invalidateCreationPreview(true)
                    }
                    Label {
                        visible: !!root.mission.creationError; objectName: "missionCreationError"
                        text: root.mission.creationError; color: Theme.danger; textFormat: Text.PlainText
                        Layout.fillWidth: true; wrapMode: Text.WrapAnywhere
                    }
                    Label {
                        visible: (root.mission.creationPreview.changed_files || []).length > 0
                        text: "可选未提交文件（默认均不纳入）"; color: Theme.secondary; Layout.fillWidth: true; wrapMode: Text.Wrap
                    }
                    Repeater {
                        model: root.mission.creationPreview.changed_files || []
                        delegate: Controls.AppCheckBox {
                            id: baselineFile; objectName: "missionBaselineFile"; required property string modelData
                            Layout.fillWidth: true; text: modelData; checked: root.baselinePaths.indexOf(modelData) >= 0
                            onToggled: {
                                var paths = root.baselinePaths.slice()
                                if (checked) paths.push(modelData)
                                else paths = paths.filter(function(path) { return path !== modelData })
                                root.baselinePaths = paths; root.mission.invalidateCreationPreview()
                            }
                        }
                    }
                    Label {
                        visible: root.baselinePaths.length > 0 && !root.mission.creationReady
                        text: "文件选择已变化，请重新预览补丁。"; color: Theme.warning; Layout.fillWidth: true; wrapMode: Text.Wrap
                    }
                    Controls.LongText {
                        objectName: "missionBaselinePatch"; visible: root.mission.creationReady && root.baselinePaths.length > 0
                        Layout.fillWidth: true; title: "纳入任务的补丁"; text: root.mission.creationPreview.patch || ""
                        maximumHeight: 180
                    }
                    Controls.LongText {
                        objectName: "missionBuildSelection"; visible: root.mission.creationReady
                        Layout.fillWidth: true; title: "冻结的构建配置"; text: JSON.stringify(root.mission.creationPreview.build || {}, null, 2)
                        maximumHeight: 180
                    }
                    Controls.AppCheckBox {
                        id: baselineConfirmation; objectName: "missionBaselineConfirmation"; text: "确认将上述补丁纳入任务基线"
                        Layout.fillWidth: true; Layout.minimumWidth: 0
                        visible: root.baselinePaths.length > 0; enabled: root.mission.creationReady
                    }
                }
                GridLayout {
                    Layout.row: creationGrid.actionsInHeader ? 0 : 3
                    Layout.column: creationGrid.actionsInHeader ? 1 : 0
                    Layout.columnSpan: creationGrid.actionsInHeader ? 1 : 2
                    Layout.alignment: Qt.AlignRight
                    Layout.fillWidth: true
                    columns: root.composerMode && creationGrid.width > 340 ? 3 : 1
                    columnSpacing: Theme.spaceSm
                    Item { visible: parent.columns === 3; Layout.fillWidth: true }
                    Controls.ActionButton {
                        objectName: "missionPreviewButton"
                        text: root.mission.previewLoading ? "正在预览…" : root.mission.creationReady ? "重新预览" : root.composerMode ? "预览任务基线" : "预览任务基线与构建配置"
                        icon.source: Theme.icon(root.mission.creationReady ? "refresh" : "arrow-right")
                        LayoutMirroring.enabled: !root.mission.creationReady
                        horizontalPadding: Theme.spaceLg
                        highlighted: root.composerMode && !root.mission.creationReady
                        Layout.fillWidth: parent.columns === 1
                        enabled: !root.mission.busy && !root.mission.previewLoading && !!repositoryInput.text.trim()
                        onClicked: root.mission.previewDraft(root.draftForm())
                    }
                    Controls.ActionButton {
                        objectName: "missionCreateButton"
                        icon.source: Theme.icon("check")
                        text: root.mission.busy ? "创建中…" : root.requiresInitialization ? "初始化并创建任务" : "创建 Agent 任务"
                        visible: !root.composerMode || root.mission.creationReady
                        highlighted: true; Layout.fillWidth: parent.columns === 1
                        enabled: !root.mission.busy && root.mission.creationReady && !!requestInput.text.trim()
                            && !!repositoryInput.text.trim() && (!root.baselinePaths.length || baselineConfirmation.checked)
                            && (!root.requiresInitialization || initializationConfirmation.checked)
                        onClicked: root.submitMission()
                    }
                }
            }
            Loader {
                Layout.fillWidth: true
                active: !root.composerMode; visible: active
                sourceComponent: MissionHistory { mission: root.mission }
            }
        }
    }
}
