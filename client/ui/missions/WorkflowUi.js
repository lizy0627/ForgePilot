.pragma library

// Presentation only: records and their backend states are never changed here.
var stageDefinitions = [
    {id: "analysis", title: "分析与规划", description: "分析任务目标和影响范围，制定执行方案与验收条件。"},
    {id: "approval", title: "方案审批", description: "核对方案、允许修改的文件和验收条件。"},
    {id: "implementation", title: "代码实现", description: "准备执行环境，在批准的范围内修改代码。"},
    {id: "verification", title: "验证与审查", description: "构建、测试并独立审查代码修改。"},
    {id: "delivery", title: "成果交付", description: "汇总修改与验证结果，预览并确认交付操作。"}
];

var statusLabels = {
    pending: "待执行", ready: "已就绪", running: "执行中", awaiting_human: "等待处理",
    succeeded: "已完成", completed: "已完成", failed: "执行失败", interrupted: "已中断", retryable: "等待重试",
    skipped: "已跳过", cancelled: "已取消", needs_repair: "需要修复"
};

function list(model) {
    if (!model) return [];
    var result = [];
    var count = typeof model.count === "number" ? model.count : model.length;
    for (var i = 0; i < (count || 0); ++i)
        result.push(typeof model.get === "function" ? model.get(i) : model[i]);
    return result;
}

function nodes(graph) { return list(graph); }
function idOf(record) { return record ? (record.nodeId || record.node_id || "") : ""; }
function reviewPause(node) {
    return node.status === "awaiting_human" && /^reviewer_\d+$/.test(idOf(node));
}

function statusLabel(status, node) {
    if (status === "awaiting_human" && node) {
        if (node.pendingAction === "scope_expansion") return "扩围待审批";
        if ((node.actions || []).includes("resume")) return "等待恢复";
        if (reviewPause(node)) return "等待人工验证";
        if (idOf(node) === "execution_approval") return "等待审批";
    }
    return statusLabels[status] || "状态未知";
}

function taskStatusLabel(status, node) {
    var label = statusLabel(status, node);
    if (node.status !== status || node.pendingAction === "execution"
            || !["running", "awaiting_human", "retryable", "interrupted", "failed"].includes(status)) return label;
    return label + " · " + nodeTitle(node);
}

function scopeProposal(mission, node) {
    var proposal = mission.approval.scopeExpansion;
    if (mission.status === "awaiting_human" && node.status === "awaiting_human" && proposal
            && proposal.task_id === mission.taskId && proposal.revision === mission.revision
            && proposal.node_id === idOf(node) && proposal.attempt === node.attempt
            && (proposal.status === "pending" || proposal.status === "rejected")) return proposal;
    return {};
}

function pauseReason(node) {
    var result = node.result || {};
    return result.decision_summary || result.error_summary || "节点未提供暂停原因。";
}
function artifactId(record) { return record.artifactId || record.artifact_id || ""; }
function artifactType(record) { return record.artifactType || record.artifact_type || ""; }

function skillFocus(id) {
    return ({root_cause_analysis: "问题根因", impact_test_analysis: "影响范围与测试"})[id] || nodeTitle({nodeId: id});
}

function verificationLabel(method) {
    return ({build: "构建", test: "测试", ctest: "CTest 测试", protected_test: "受保护测试",
             static_analysis: "静态分析", inspection: "代码检查", manual: "人工验证"})[method] || method;
}

function riskLabel(level) {
    return ({low: "低", medium: "中", high: "高", critical: "极高"})[level] || level || "—";
}

function changeLabel(type) {
    return ({added: "新增", deleted: "删除", modified: "修改"})[type] || type;
}

function evidenceSource(source) {
    return ({local_repository: "本地仓库", rag: "项目索引", external: "外部来源",
             user: "用户提供", approved_mcp: "已授权的 MCP 工具", tool_output: "工具输出"})[source] || source;
}

function validationSummary(data) {
    var builds = (data.commands || []).filter(command => command.kind === "build");
    var result = !builds.length ? "无构建记录" : builds.every(command => command.exit_code === 0) ? "构建通过" : "构建失败";
    return result + " · 测试通过 " + data.tests_passed + " 项，失败 " + data.tests_failed + " 项";
}

function skillMatchDetails(content) {
    var lines = [];
    if (content.summary) lines.push("推荐摘要 · " + content.summary);
    if (content.keyword_groups && content.keyword_groups.length)
        lines.push("关键词组 · " + content.keyword_groups.map(function(group) { return group.join(" + "); }).join("、"));
    if (content.exclusions && content.exclusions.length) lines.push("排除条件 · " + content.exclusions.join("、"));
    if (content.project_tags && content.project_tags.length) lines.push("项目标签 · " + content.project_tags.join("、"));
    if (content.task_types && content.task_types.length)
        lines.push("任务类型 · " + content.task_types.map(type => type === "bug_fix" ? "缺陷修复" : "功能开发").join("、"));
    return lines.join("\n");
}

// Persisted Artifacts are immutable. Their identity and verified content hash
// describe the complete reader payload without serializing large Diff/log text.
function sameArtifacts(current, next) {
    if (current.length !== next.length) return false;
    for (var i = 0; i < current.length; ++i) {
        var id = artifactId(current[i]);
        var hash = current[i].contentHash || current[i].content_sha256;
        if (!id || !hash || id !== artifactId(next[i])
                || hash !== (next[i].contentHash || next[i].content_sha256)) return false;
    }
    return true;
}

function stageId(record) {
    var id = idOf(record);
    if (["analyze_task", "plan_task", "draft_task_spec", "analyst_fanout", "root_cause_analysis",
         "impact_test_analysis", "join_evidence", "generate_plan", "generalist_analysis", "generalist_plan"].includes(id)) return "analysis";
    if (id === "execution_approval") return "approval";
    if (id === "baseline_capture" || id === "implementer") return "implementation";
    if (/^(validation|reviewer|repair)_\d+$/.test(id)) return "verification";
    if (id === "delivery_bundle") return "delivery";
    return "other";
}

function nodeTitle(record) {
    var id = idOf(record);
    var titles = {
        analyze_task: "综合项目分析", plan_task: "生成执行方案",
        draft_task_spec: "明确任务需求", analyst_fanout: "分配分析任务",
        root_cause_analysis: "分析问题根因", impact_test_analysis: "分析影响与测试",
        join_evidence: "汇总分析证据", generate_plan: "制定执行计划",
        generalist_analysis: "分析任务证据", generalist_plan: "制定执行计划",
        execution_approval: "人工审批", baseline_capture: "采集执行基线",
        implementer: "实现代码修改", delivery_bundle: "准备交付结果"
    };
    if (titles[id]) return titles[id];
    var round = /^(validation|reviewer|repair)_(\d+)$/.exec(id);
    if (round) {
        var number = Number(round[2]);
        if (number === 0) return round[1] === "validation" ? "构建与测试" : "独立代码审查";
        return "第 " + number + " 轮" + ({repair: "自动修复", validation: "重新验证", reviewer: "重新审查"})[round[1]];
    }
    return "其他步骤";
}

function nodeDescription(record) {
    var id = idOf(record);
    var descriptions = {
        analyze_task: "结合任务目标和项目代码，分析问题根因或实现思路、影响范围与测试要求。",
        plan_task: "根据分析结果确定预计修改的文件、实施步骤和验收条件。",
        draft_task_spec: "将请求整理为目标、验收条件、修改范围和风险。",
        analyst_fanout: "将只读分析分配给根因分析和影响测试分析节点。",
        root_cause_analysis: "读取仓库代码，定位根因并给出可核查的证据。",
        impact_test_analysis: "检查改动影响、兼容性和需要验证的测试。",
        generalist_analysis: "读取仓库，分析根因、影响和测试证据。",
        join_evidence: "合并分析结果，核对证据位置和文件版本。",
        generate_plan: "结合需求和证据生成步骤、范围、风险及验证方式。",
        generalist_plan: "结合任务证据生成执行步骤与验证方式。",
        execution_approval: "核对修改目标、允许范围、实施步骤和验收条件。",
        baseline_capture: "检查构建配置、测试和工作区状态，为代码修改准备执行环境。",
        implementer: "在隔离工作区按批准范围实现修改，记录实际代码变更。",
        delivery_bundle: "汇总修改和审查结论，准备补丁。最终交付需要预览并确认。"
    };
    if (descriptions[id]) return descriptions[id];
    if (/^validation_\d+$/.test(id)) return "运行构建、测试、修改范围和完整性检查。";
    if (/^reviewer_\d+$/.test(id)) return "独立审查本轮变更与验收条件，决定是否建议交付。";
    if (/^repair_\d+$/.test(id)) return "在批准范围内修复上一轮验证或审查发现的问题。";
    return "保留原始节点状态和执行结果，可在详情中核对。";
}

function artifactsForNode(artifacts, record) {
    if (!record) return [];
    // A retried node keeps the previous result until its new attempt finishes.
    if (record.status === "ready" || record.status === "running") return [];
    var all = list(artifacts);
    var ids = record.result ? (record.result.output_artifact_ids || []) : [];
    var found = [];
    if (ids.length) {
        // A missing referenced output stays missing until synchronization catches up.
        // Falling back here could display a report from a previous attempt.
        for (var i = 0; i < ids.length; ++i)
            for (var j = 0; j < all.length; ++j)
                if (artifactId(all[j]) === ids[i]) { found.push(all[j]); break; }
        return found;
    }
    var id = idOf(record);
    if (!id) return [];
    for (var k = 0; k < all.length; ++k)
        if ((all[k].producerNode || all[k].producer_node) === id) found.push(all[k]);
    return found;
}

function visualStatus(record, artifacts) {
    var systemStatus = (record && record.status) || "pending";
    var needsRepair = false;
    var description = record && record.result ? (record.result.decision_summary || record.result.error_summary || "") : "";
    var route = record && record.result && record.result.next_route;
    if (systemStatus === "succeeded" && route) {
        needsRepair = route === "repair";
    } else if (systemStatus === "succeeded" && stageId(record) === "verification") {
        // Historical results can lack an explicit route.
        var outputs = artifactsForNode(artifacts, record);
        for (var i = 0; i < outputs.length; ++i) {
            var type = artifactType(outputs[i]);
            var content = outputs[i].content || {};
            if (type === "ValidationReport") {
                if ((content.status && content.status !== "passed")
                        || (content.failure_classification && content.failure_classification !== "none")
                        || Number(content.tests_failed || 0) > 0 || content.tests_passed === 0) needsRepair = true;
                var checks = ["workspace_integrity", "test_integrity", "diff_scope"];
                for (var check = 0; check < checks.length; ++check)
                    if (content[checks[check]] && content[checks[check]] !== "passed") needsRepair = true;
                if (content.hidden_oracle && ["passed", "not_run"].indexOf(content.hidden_oracle) < 0) needsRepair = true;
                var commands = content.commands || [];
                for (var command = 0; command < commands.length; ++command)
                    if (typeof commands[command].exit_code === "number" && commands[command].exit_code !== 0) needsRepair = true;
            }
            if (type === "ReviewReport") {
                if ((content.verdict && content.verdict !== "approve") || content.recommend_delivery === false
                        || (content.blocking_issues || []).length) needsRepair = true;
                var criteria = content.acceptance_criteria || [];
                for (var c = 0; c < criteria.length; ++c)
                    if (criteria[c].status && criteria[c].status !== "met") needsRepair = true;
            }
        }
    }
    var status = needsRepair ? "needs_repair" : systemStatus === "completed" ? "succeeded" : systemStatus;
    if (needsRepair) description = "本轮发现需要修复的问题，详见下方报告。";
    return {status: status, label: statusLabel(status, record),
            description: description, needsRepair: needsRepair, systemStatus: systemStatus};
}

function executed(record) {
    // Unused conditional branches are marked skipped/cancelled without running.
    if (record.status === "skipped") return false;
    return record.attempt > 0 || ["running", "awaiting_human", "succeeded", "completed", "failed", "interrupted", "retryable"].includes(record.status);
}

function visibleNodes(graph) {
    var records = nodes(graph);
    // A ready repair has been scheduled. Cancellation also marks every unused
    // round cancelled, but without an attempt.
    var rounds = new Set();
    for (var record of records) {
        var repair = /^repair_(\d+)$/.exec(idOf(record));
        if (repair && (record.status === "ready" || executed(record))) rounds.add(repair[1]);
    }
    return records.filter(function(node) {
        var step = /^(validation|reviewer|repair)_(\d+)$/.exec(idOf(node));
        if (!step) return true;
        return node.status !== "skipped" && (step[2] === "0" || rounds.has(step[2]) || executed(node));
    });
}

function currentRecord(records) {
    var priority = ["running", "awaiting_human", "retryable", "interrupted", "failed", "ready", "cancelled"];
    for (var p = 0; p < priority.length; ++p)
        for (var i = 0; i < records.length; ++i)
            if (records[i].status === priority[p]) return records[i];
    for (var last = records.length - 1; last >= 0; --last)
        if (executed(records[last])) return records[last];
    for (var first = 0; first < records.length; ++first)
        if (records[first].status === "pending") return records[first];
    return records.length ? records[0] : null;
}

function activeNodeId(graph) { return idOf(currentRecord(visibleNodes(graph))); }

function buildStages(graph, artifacts) {
    var records = visibleNodes(graph);
    if (!records.length) return [];
    var groups = {};
    for (var record of records) {
        var key = stageId(record);
        if (!groups[key]) groups[key] = [];
        groups[key].push(record);
    }
    var definitions = stageDefinitions.slice();
    if (groups.other) definitions.push({id: "other", title: "其他步骤", description: "查看其他历史步骤。"});
    return definitions.map(function(definition) {
        var steps = groups[definition.id] || [];
        var current = currentRecord(steps);
        var visual = visualStatus(current, artifacts);
        var status = visual.status;
        if (status === "succeeded" && steps.some(node => node.status === "pending")) status = "running";
        return {id: definition.id, title: definition.title, nodes: steps, currentNodeId: idOf(current),
                status: status, label: statusLabel(status, current),
                summary: status === "pending" ? definition.description : nodeTitle(current) + " · " + visual.label};
    });
}
