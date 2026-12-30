.pragma library
.import "../components/Theme.js" as Theme
var labels = {ready:"已就绪", pending:"待执行", running:"执行中", awaiting_human:"等待确认", succeeded:"已成功", failed:"失败", interrupted:"已中断", skipped:"已跳过", retryable:"可重试", cancelled:"已取消"};
var colors = {ready:Theme.muted, pending:Theme.muted, running:Theme.accent, awaiting_human:Theme.warning,
              succeeded:Theme.success, failed:Theme.danger, interrupted:Theme.warning,
              skipped:Theme.disabledText, retryable:Theme.purple, cancelled:Theme.muted};
function label(status) { return labels[status] || (status ? "状态：" + status : "未开始"); }
function color(status) { return colors[status] || Theme.secondary; }
function isTerminal(status) { return ["succeeded", "completed", "failed", "cancelled", "skipped"].indexOf(status) >= 0; }
function appendActivity(events, event) {
    return events.slice(-19).concat([{
        event_type: event.event_type, node_id: event.node_id, timestamp: event.timestamp,
        state: (event.data && event.data.state) || event.state || ""
    }]);
}
function artifact(model, type) {
    if (!model) return {};
    var count = model.count;
    for (var i = count - 1; i >= 0; --i) {
        var item = model.get(i);
        if (item.artifactType === type) return item;
    }
    return {};
}
function artifactById(model, id) {
    if (!model || !id) return {};
    var count = model.count;
    for (var i = 0; i < count; ++i) {
        var item = model.get(i);
        if (item.artifactId === id) return item;
    }
    return {};
}
function lines(list) { return list && list.length ? list.join("、") : "无"; }
function repositoryName(path) { return path.replace(/\\/g, "/").split("/").filter(Boolean).pop() || path; }
function candidateLabel(status, undoPending) {
    if (undoPending) return "撤销尚未完成"
    return ({applying: "正在恢复基线文件", validating: "正在验证和审查当前候选", ready: "当前候选已通过验证和审查",
             editing: "Agent 正在按选区要求修改", awaiting_scope: "请确认是否扩大修改范围",
             edit_failed: "选区修改未完成，请核对当前候选",
             failed: "当前候选未通过验证或审查", interrupted: "当前候选的处理已中断", empty: "无待交付改动",
             unavailable: "无法读取当前候选，请刷新任务"})[status] || "";
}
function isBootstrap(snapshot) {
    var context = snapshot && snapshot.project_context;
    return !!context && context.mode === "bootstrap";
}
function initializationNotice(snapshot) {
    if (!isBootstrap(snapshot)) return "";
    var count = snapshot.project_context.initial_file_count;
    return count ? "新建项目 · 保留 " + count + " 个起步文件" : "新建项目 · 空文件基线";
}
function emptyEvidenceText(snapshot) {
    if (isBootstrap(snapshot) && snapshot.project_context.initial_file_count > 0)
        return "当前基线仅含起步文件。以下为项目结构与测试方案分析。";
    return isBootstrap(snapshot) ? "当前基线为空，无既有代码证据。以下为项目结构与测试方案分析。"
        : "分析证据为空，请检查分析结果与执行状态。";
}
function nodeFailure(result) {
    var code = result.error_summary || "", reason = result.decision_summary || "";
    if (!reason || reason === code) reason = "执行失败，请结合错误码检查任务状态与执行记录。";
    var metrics = result.metrics || {};
    return reason + "\n错误码：" + code + (result.failure_kind ? "\n类型：" + result.failure_kind : "")
        + "\n模型调用：" + (metrics.model_calls || 0) + " · 工具调用：" + (metrics.tool_calls || 0)
        + " · 耗时：" + (metrics.duration_ms || 0) + " ms";
}
function state(mission, hasData) {
    if (!mission || !mission.taskId) return "empty";
    if (mission.error && !mission.synchronized) return "error";
    if (mission.connectionState === "reconnecting" || mission.connectionState === "recovering" || mission.connectionState === "error") return "degraded";
    if (!mission.synchronized) return "loading";
    if (mission.status === "interrupted" || mission.snapshot.recovery_required) return "interrupted";
    if (mission.status === "awaiting_human") return "awaiting_human";
    if (["succeeded", "failed", "cancelled"].indexOf(mission.status) >= 0) return "completed";
    return hasData ? "ready" : "empty";
}
function stateText(state, emptyText) {
    var text = {loading:"正在加载当前任务…", error:"读取失败，请刷新任务。", degraded:"连接中断，正在重新同步；操作暂不可用。", interrupted:"任务已中断，请检查恢复预览。", awaiting_human:"任务正在等待人工处理。", completed:"任务已结束。"};
    return state === "empty" ? emptyText : (text[state] || "");
}
