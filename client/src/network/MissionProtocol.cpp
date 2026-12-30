#include "MissionProtocol.h"
#include "CreateMissionRequest.h"
#include "Protocol.h"
#include <QDateTime>
#include <QJsonArray>
#include <QRegularExpression>
#include <QSet>
#include <limits>

namespace {
bool text(const QJsonValue &v, bool empty = false) { return v.isString() && (empty || !v.toString().isEmpty()); }
bool nullableText(const QJsonValue &v) { return v.isNull() || text(v); }
bool nullableAnyText(const QJsonValue &v) { return v.isNull() || v.isString(); }
bool integer(const QJsonValue &v, qint64 minimum = 0) {
    if (!v.isDouble()) return false;
    const auto n = v.toInteger(std::numeric_limits<qint64>::min());
    return n >= minimum && n <= std::numeric_limits<qint64>::max() - 1 && QJsonValue(n) == v;
}
bool strings(const QJsonValue &v) {
    if (!v.isArray()) return false;
    for (const auto &item : v.toArray()) if (!text(item)) return false;
    return true;
}
bool serverIds(const QJsonValue &value) {
    if (!value.isArray() || value.toArray().size() > 4) return false;
    QSet<QString> ids;
    for (const auto &entry : value.toArray()) {
        if (!entry.isString() || !MissionProtocol::validId(entry.toString()) || ids.contains(entry.toString())) return false;
        ids.insert(entry.toString());
    }
    return true;
}
bool toolContext(const QJsonValue &value) {
    if (!value.isObject()) return false;
    const auto context = value.toObject();
    for (const auto &name : {"rag", "clangd", "mcp"}) {
        if (!context.value(name).isObject()) return false;
        const auto state = context.value(name).toObject();
        if (!state.value("used").isBool() || !strings(state.value("fallback_reasons"))) return false;
        if (QString(name) != "mcp" && !state.value("enabled").isBool()) return false;
        if (QString(name) == "rag" && !state.value("requested").isBool()) return false;
    }
    const auto mcp = context.value("mcp").toObject();
    if (!serverIds(mcp.value("server_ids")) || !mcp.value("servers").isArray()) return false;
    QSet<QString> seen;
    for (const auto &value : mcp.value("servers").toArray()) {
        if (!value.isObject()) return false;
        const auto server = value.toObject();
        const auto id = server.value("server_id").toString();
        if (!mcp.value("server_ids").toArray().contains(id) || seen.contains(id)
            || !text(server.value("name")) || !strings(server.value("tools"))) return false;
        seen.insert(id);
    }
    return seen.size() == mcp.value("server_ids").toArray().size();
}
bool objects(const QJsonValue &v) {
    if (!v.isArray()) return false;
    for (const auto &item : v.toArray()) if (!item.isObject()) return false;
    return true;
}
bool stamp(const QJsonValue &v) { return text(v) && QDateTime::fromString(v.toString(), Qt::ISODateWithMs).isValid(); }
bool oneOf(const QJsonValue &v, const QSet<QString> &choices) { return v.isString() && choices.contains(v.toString()); }
bool retryActions(const QJsonValue &value) {
    if (!value.isArray()) return false;
    QSet<QString> seen;
    for (const auto &entry : value.toArray()) {
        if (!oneOf(entry, {"retry", "resume"}) || seen.contains(entry.toString())) return false;
        seen.insert(entry.toString());
    }
    return true;
}
bool only(const QJsonObject &o, const QSet<QString> &fields) {
    for (auto it = o.begin(); it != o.end(); ++it) if (!fields.contains(it.key())) return false;
    return true;
}
bool optional(const QJsonObject &o, const QString &name, bool (*check)(const QJsonValue &)) {
    return !o.contains(name) || check(o.value(name));
}
bool changeFeedback(const QJsonObject &o) {
    const auto start = o.value("start_line"), end = o.value("end_line");
    const auto from = o.value("start_column"), to = o.value("end_column");
    return MissionProtocol::validHash(o.value("candidate_id")) && MissionProtocol::validHash(o.value("version_id"))
        && text(o.value("path")) && !o.value("requirement").toString().trimmed().isEmpty()
        && integer(start, 1) && integer(end, 1) && integer(from) && integer(to)
        && (start.toInteger() < end.toInteger() || (start == end && from.toInteger() < to.toInteger()));
}
bool projectContext(const QJsonValue &value) {
    if (value.isNull()) return true;
    if (!value.isObject()) return false;
    const auto context = value.toObject();
    static const QRegularExpression hash("^(?:[0-9a-f]{40}|[0-9a-f]{64})$");
    if (!only(context, {"mode", "base_commit", "initial_file_count", "initial_file_hashes"})
        || context.value("mode") != "bootstrap" || !hash.match(context.value("base_commit").toString()).hasMatch()
        || !integer(context.value("initial_file_count"))) return false;
    const auto files = context.value("initial_file_hashes");
    if (files.isUndefined()) return context.value("initial_file_count").toInteger() == 0;
    const auto hashes = files.toObject();
    if (!files.isObject() || hashes.size() != context.value("initial_file_count").toInteger()) return false;
    for (auto it = hashes.begin(); it != hashes.end(); ++it)
        if (it.key().isEmpty() || it.value().toString().size() != 64 || !MissionProtocol::validHash(it.value())) return false;
    return true;
}
bool initializationPreview(const QJsonObject &plan) {
    if (!text(plan.value("target_path")) || !nullableText(plan.value("original_branch"))
        || !strings(plan.value("preserved_files")) || !strings(plan.value("operations"))) return false;
    const auto kind = plan.value("kind");
    const auto actions = plan.value("operations").toArray();
    if (kind == "directory") return plan.value("original_branch").isNull()
        && actions == QJsonArray{"git_init", "empty_commit"};
    if (kind == "unborn") return text(plan.value("original_branch")) && actions == QJsonArray{"empty_commit"};
    return (kind == "starter" || kind == "existing") && actions.isEmpty();
}
bool skillIdentity(const QJsonObject &skill) {
    static const QRegularExpression idPattern(QRegularExpression::anchoredPattern("[a-zA-Z0-9][a-zA-Z0-9._:-]{0,255}"));
    return idPattern.match(skill.value("skill_id").toString()).hasMatch()
        && integer(skill.value("version"), 1) && skill.value("content_sha256").toString().size() == 64
        && MissionProtocol::validHash(skill.value("content_sha256"));
}
bool selectedSkills(const QJsonValue &value, int limit) {
    if (!value.isArray() || value.toArray().size() > limit) return false;
    QSet<QString> ids;
    for (const auto &entry : value.toArray()) {
        const auto skill = entry.toObject();
        const auto id = skill.value("skill_id").toString();
        if (!only(skill, {"skill_id", "version", "content_sha256"}) || !skillIdentity(skill) || ids.contains(id)) return false;
        ids.insert(id);
    }
    return true;
}
bool recommendationText(const QJsonValue &value, qsizetype maxLength) {
    const auto text = value.toString();
    return !text.trimmed().isEmpty() && !text.contains(QChar::Null) && text.isValidUtf16()
        && text.size() <= 2 * maxLength && text.toUcs4().size() <= maxLength;
}
bool recommendationRequest(const QJsonObject &body) {
    if (!only(body, {"description", "task_type", "project_tags"}) || !recommendationText(body.value("description"), 8192)
        || (body.contains("task_type") && !oneOf(body.value("task_type"), {"auto", "bug_fix", "feature"}))) return false;
    if (!body.contains("project_tags")) return true;
    const auto tags = body.value("project_tags");
    if (!tags.isArray() || tags.toArray().size() > 32) return false;
    for (const auto &tag : tags.toArray()) if (!recommendationText(tag, 256)) return false;
    return true;
}
bool recommendations(const QJsonValue &value) {
    if (!value.isArray() || value.toArray().size() > 3) return false;
    QSet<QString> ids;
    for (const auto &entry : value.toArray()) {
        const auto skill = entry.toObject();
        const auto id = skill.value("skill_id").toString();
        const auto reasons = skill.value("reasons");
        if (!skillIdentity(skill) || ids.contains(id) || !text(skill.value("name")) || !skill.value("summary").isString()
            || !strings(reasons) || reasons.toArray().isEmpty()) return false;
        ids.insert(id);
    }
    return true;
}
bool missionSkills(const QJsonObject &o) {
    // Existing missions follow the limits of their frozen snapshot format.
    constexpr int maxFrozenSkillsV1 = 2;
    if (!selectedSkills(o.value("selected_skills"), maxFrozenSkillsV1) || !o.value("injections").isArray()) return false;
    const auto selected = o.value("selected_skills").toArray();
    for (const auto &entry : o.value("injections").toArray()) {
        auto skill = entry.toObject();
        // New missions inject both skill topics into the combined analysis.
        const auto node = skill.take("node_id").toString();
        if ((node != "analyze_task" && !MissionProtocol::selectableSkillStages().contains(node))
            || !integer(skill.take("attempt"), 1) || !selected.contains(skill)) return false;
    }
    return true;
}
bool nodeType(const QJsonValue &v) {
    return oneOf(v, {"agent", "deterministic", "parallel_fanout", "join", "human_gate", "conditional", "checkpoint", "delivery"});
}
bool metrics(const QJsonObject &o) {
    for (const auto &key : {"duration_ms", "model_calls", "tool_calls", "total_tokens"}) if (!integer(o.value(key))) return false;
    return true;
}
bool result(const QJsonValue &v) {
    if (v.isNull()) return true;
    if (!v.isObject()) return false;
    const auto o = v.toObject();
    return oneOf(o.value("status"), {"succeeded", "failed", "retryable", "awaiting_human", "cancelled", "interrupted"}) && strings(o.value("output_artifact_ids"))
        && text(o.value("decision_summary"), true) && nullableText(o.value("next_route"))
        && o.value("retryable").isBool() && o.value("metrics").isObject() && metrics(o.value("metrics").toObject())
        && nullableText(o.value("failure_kind")) && nullableAnyText(o.value("error_summary"));
}
bool review(const QJsonValue &v, const QString &id, qint64 revision) {
    if (v.isNull()) return true;
    if (!v.isObject()) return false;
    const auto o = v.toObject();
    return o.value("task_id").toString() == id && MissionProtocol::validRevision(o.value("revision"))
        && o.value("revision").toInteger() <= revision
        && MissionProtocol::validId(o.value("task_spec_artifact_id").toString())
        && MissionProtocol::validId(o.value("plan_artifact_id").toString())
        && MissionProtocol::validHash(o.value("task_spec_hash")) && MissionProtocol::validHash(o.value("plan_hash"))
        && MissionProtocol::validHash(o.value("scope_hash")) && MissionProtocol::validHash(o.value("review_hash"));
}
bool validArtifactEnvelope(const QJsonObject &o) {
    if (!MissionProtocol::validId(o.value("artifact_id").toString()) || !MissionProtocol::validId(o.value("task_id").toString())
        || o.value("artifact_type").toString().trimmed().isEmpty() || o.value("schema_version").toString() != "1.0"
        || !text(o.value("producer")) || !text(o.value("producer_node")) || !stamp(o.value("created_at"))
        || !MissionProtocol::validHash(o.value("content_sha256")) || !strings(o.value("parent_artifact_ids"))
        || !o.value("content").isObject()) return false;
    for (const auto &id : o.value("parent_artifact_ids").toArray()) if (!MissionProtocol::validId(id.toString())) return false;
    return true;
}
bool validArtifactContent(const QJsonObject &artifact, bool allowUnknownType) {
    const auto type = artifact.value("artifact_type").toString();
    const auto o = artifact.value("content").toObject();
    if (type == "EvidenceBundle") {
        if (!text(o.value("summary")) || !objects(o.value("items"))) return false;
        for (const auto &v : o.value("items").toArray()) {
            const auto e = v.toObject();
            if (!text(e.value("evidence_id")) || !text(e.value("claim")) || !text(e.value("reason"))
                || !oneOf(e.value("source"), {"local_repository", "rag", "external", "user", "approved_mcp", "tool_output"}) || !e.value("confidence").isDouble()
                || e.value("confidence").toDouble() < 0 || e.value("confidence").toDouble() > 1) return false;
            for (const auto &k : {"path", "symbol"}) if (!nullableText(e.value(k))) return false;
            for (const auto &k : {"start_line", "end_line"}) if (!e.value(k).isNull() && !integer(e.value(k), 1)) return false;
            if (!e.value("file_hash").isNull() && !MissionProtocol::validHash(e.value("file_hash"))) return false;
            if (e.value("start_line").isNull() != e.value("end_line").isNull()
                || (!e.value("start_line").isNull() && e.value("end_line").toInteger() < e.value("start_line").toInteger())
                || (e.value("path").isNull() && (!e.value("start_line").isNull() || !e.value("file_hash").isNull()))) return false;
        }
        return true;
    }
    if (type == "ChangeSet") {
        if (!text(o.value("summary")) || !objects(o.value("files"))
            || !MissionProtocol::validId(o.value("execution_plan_artifact_id").toString())
            || !o.value("requires_additional_approval").isBool()) return false;
        for (const auto &v : o.value("files").toArray()) {
            const auto f = v.toObject();
            if (!text(f.value("path")) || !text(f.value("unified_diff"))
                || !oneOf(f.value("change_type"), {"added", "modified", "deleted"})
                || !strings(f.value("plan_step_ids")) || !strings(f.value("acceptance_criteria_ids"))
                || !oneOf(f.value("test_change"), {"none", "new_test", "existing_test", "production_and_test"})) return false;
            for (const auto &k : {"before_sha256", "after_sha256"})
                if (!f.value(k).isNull() && !MissionProtocol::validHash(f.value(k))) return false;
            const auto kind = f.value("change_type").toString();
            if ((kind == "added" && (!f.value("before_sha256").isNull() || f.value("after_sha256").isNull()))
                || (kind == "deleted" && (f.value("before_sha256").isNull() || !f.value("after_sha256").isNull()))
                || (kind == "modified" && (f.value("before_sha256").isNull() || f.value("after_sha256").isNull()))) return false;
        }
        return true;
    }
    if (type == "ValidationReport") {
        if (!text(o.value("toolchain_profile")) || !objects(o.value("commands")) || !text(o.value("summary"))
            || !oneOf(o.value("status"), {"passed", "failed", "cancelled", "timed_out"})
            || !integer(o.value("tests_passed")) || !integer(o.value("tests_failed"))
            || !strings(o.value("compile_errors")) || !strings(o.value("log_artifact_ids"))
            || !oneOf(o.value("hidden_oracle"), {"not_run", "passed", "failed"})
            || !oneOf(o.value("test_integrity"), {"not_checked", "passed", "failed"})
            || !oneOf(o.value("failure_classification"), {"none", "compile", "test", "timeout", "policy", "infrastructure", "cancelled", "unknown", "code_failure", "infrastructure_failure", "policy_failure"})
            || (o.contains("pipeline_stages") && !strings(o.value("pipeline_stages")))) return false;
        for (const auto &key : {"workspace_integrity", "diff_scope"})
            if (o.contains(key) && !oneOf(o.value(key), {"not_checked", "passed", "failed"})) return false;
        bool failedCommand = false;
        for (const auto &v : o.value("commands").toArray()) {
            const auto c = v.toObject();
            if (!oneOf(c.value("kind"), {"configure", "build", "test", "protected_test", "integrity", "custom"}) || !text(c.value("command_summary")) || !stamp(c.value("started_at"))
                || !stamp(c.value("finished_at")) || !integer(c.value("exit_code"), -2147483648LL)
                || c.value("exit_code").toInteger() > 2147483647LL || !text(c.value("output_summary"), true)) return false;
            failedCommand |= c.value("exit_code").toInteger() != 0;
        }
        const bool passed = o.value("status").toString() == "passed";
        if (passed && (failedCommand || o.value("tests_failed").toInteger() || o.value("failure_classification").toString() != "none")) return false;
        if (!passed && o.value("failure_classification").toString() == "none") return false;
        return true;
    }
    if (type == "TaskSpec") {
        if (!text(o.value("title")) || !text(o.value("objective")) || !oneOf(o.value("task_type"), {"bug_fix", "feature", "maintenance"})
            || !o.value("repository").isObject() || !o.value("problem").isObject() || !objects(o.value("acceptance_criteria"))
            || !o.value("allowed_scope").isObject() || !strings(o.value("forbidden_scope"))
            || !o.value("test_policy").isObject() || !o.value("data_policy").isObject()
            || !oneOf(o.value("risk_level"), {"low", "medium", "high", "critical"})
            || !strings(o.value("assumptions")) || (o.contains("risks") && !strings(o.value("risks")))) return false;
        const auto repo = o.value("repository").toObject(), problem = o.value("problem").toObject();
        const auto scope = o.value("allowed_scope").toObject(), tests = o.value("test_policy").toObject(), policy = o.value("data_policy").toObject();
        if (!text(repo.value("base_ref")) || !text(repo.value("toolchain_profile")) || !text(problem.value("observed_behavior"))
            || !text(problem.value("expected_behavior")) || !strings(problem.value("reproduction_steps"))
            || !strings(scope.value("path_patterns")) || scope.value("path_patterns").toArray().isEmpty()
            || !integer(scope.value("max_changed_files"), 1) || scope.value("max_changed_files").toInteger() > 1000
            || !tests.value("existing_tests_read_only").isBool() || !tests.value("allow_new_tests").isBool()
            || !strings(tests.value("modifiable_existing_test_patterns")) || !policy.value("cloud_model_allowed").isBool()
            || !policy.value("external_mcp_allowed").isBool()) return false;
        QSet<QString> ids;
        for (const auto &v : o.value("acceptance_criteria").toArray()) {
            const auto c = v.toObject(); const auto id = c.value("id").toString();
            if (id.isEmpty() || ids.contains(id) || !text(c.value("description"))
                || !oneOf(c.value("verification"), {"build", "test", "ctest", "protected_test", "static_analysis", "inspection", "manual"})) return false;
            ids.insert(id);
        }
        return !ids.isEmpty();
    }
    if (type == "ExecutionPlan") {
        if (!objects(o.value("steps")) || !text(o.value("summary")) || !MissionProtocol::validId(o.value("task_spec_artifact_id").toString())) return false;
        QSet<QString> ids;
        for (const auto &v : o.value("steps").toArray()) {
            const auto s = v.toObject(); const auto id = s.value("step_id").toString();
            if (id.isEmpty() || ids.contains(id) || !text(s.value("owner")) || !strings(s.value("depends_on"))
                || !strings(s.value("expected_files")) || !text(s.value("action")) || !strings(s.value("verification"))
                || !text(s.value("risk")) || !s.value("adds_tests").isBool() || !strings(s.value("acceptance_criteria_ids"))) return false;
            ids.insert(id);
        }
        for (const auto &v : o.value("steps").toArray()) {
            const auto s = v.toObject();
            for (const auto &dep : s.value("depends_on").toArray()) if (!ids.contains(dep.toString()) || dep == s.value("step_id")) return false;
        }
        return !ids.isEmpty();
    }
    if (type == "ReviewReport") return oneOf(o.value("verdict"), {"approve", "request_changes", "reject"})
        && objects(o.value("acceptance_criteria")) && objects(o.value("blocking_issues"))
        && strings(o.value("non_blocking_suggestions")) && o.value("recommend_delivery").isBool() && text(o.value("summary"));
    if (type == "DeliveryBundle") return MissionProtocol::validId(o.value("change_set_artifact_id").toString())
        && MissionProtocol::validId(o.value("validation_report_artifact_id").toString())
        && MissionProtocol::validId(o.value("review_report_artifact_id").toString()) && strings(o.value("changed_files"))
        && text(o.value("build_test_summary")) && text(o.value("reviewer_conclusion")) && text(o.value("usage_instructions"))
        && strings(o.value("risks")) && text(o.value("rollback"));
    return allowUnknownType;
}
bool scopeExpansion(const QJsonObject &o) {
    if (!MissionProtocol::validRevision(o.value("revision")) || !text(o.value("node_id"))
        || !integer(o.value("attempt"), 1) || !oneOf(o.value("status"), {"pending", "approved", "rejected"})
        || !integer(o.value("previous_max_changed_files"), 1) || !integer(o.value("max_changed_files"), 1)
        || !text(o.value("checkpoint_id")) || !text(o.value("replay_behavior"))
        || !o.value("partial_patch").isString()) return false;
    for (const auto &key : {"task_spec_hash", "plan_hash", "scope_hash"})
        if (!MissionProtocol::validHash(o.value(key))) return false;
    for (const auto &key : {"task_spec_artifact_id", "plan_artifact_id"})
        if (!MissionProtocol::validId(o.value(key).toString())) return false;
    const auto partial = o.value("partial_change_set_artifact_id");
    if (!partial.isNull() && !MissionProtocol::validId(partial.toString())) return false;
    const auto files = o.value("files").toArray();
    if (files.isEmpty()) return false;
    for (const auto &value : files) {
        const auto file = value.toObject();
        if (!text(file.value("path")) || !text(file.value("reason")) || !text(file.value("plan_step_id"))
            || !strings(file.value("acceptance_criteria_ids"))) return false;
    }
    return true;
}
bool artifactList(const QJsonValue &v, const QString &id, const QString &requiredType = {}) {
    if (!v.isArray()) return false;
    QSet<QString> ids;
    for (const auto &item : v.toArray()) {
        if (!item.isObject()) return false;
        const auto a = item.toObject();
        const auto artifactId = a.value("artifact_id").toString();
        if (!validArtifactEnvelope(a) || a.value("task_id").toString() != id || ids.contains(artifactId)
            || (!requiredType.isEmpty() && a.value("artifact_type").toString() != requiredType)
            || !validArtifactContent(a, requiredType.isEmpty())) return false;
        ids.insert(artifactId);
    }
    return true;
}
bool recovery(const QJsonValue &v, const QString &id, qint64 revision) {
    if (v.isNull()) return true;
    if (!v.isObject()) return false;
    const auto o = v.toObject();
    if (o.value("task_id").toString() != id || !MissionProtocol::validRevision(o.value("revision"))
        || o.value("revision").toInteger() != revision || !nullableText(o.value("blocked_reason"))) return false;
    // A blocked/terminal recovery deliberately carries an empty, unusable token.
    if (!MissionProtocol::validHash(o.value("token"))
        && !(text(o.value("blocked_reason")) && o.value("token").isString() && o.value("token").toString().isEmpty())) return false;
    if ((o.contains("checkpoint_id") && !nullableText(o.value("checkpoint_id")))
        || (o.contains("blocked_node_id") && !nullableText(o.value("blocked_node_id")))
        || (o.contains("blocked_detail") && !nullableText(o.value("blocked_detail")))
        || (o.contains("checks") && !strings(o.value("checks")))
        || (o.contains("requires_confirmation") && !o.value("requires_confirmation").isBool())
        || (o.contains("evidence") && !o.value("evidence").isNull() && !o.value("evidence").isObject())) return false;
    if (o.contains("actions")) {
        if (!objects(o.value("actions"))) return false;
        for (const auto &v : o.value("actions").toArray()) {
            const auto action = v.toObject();
            if (!text(action.value("node_id")) || !text(action.value("action"))
                || (action.contains("checkpoint_id") && !nullableText(action.value("checkpoint_id")))
                || (action.contains("artifact_ids") && !strings(action.value("artifact_ids")))) return false;
        }
    }
    return true;
}
bool delivery(const QJsonValue &v, const QString &id) {
    if (!v.isObject()) return false;
    const auto o = v.toObject();
    if (o.contains("task_id") && o.value("task_id").toString() != id) return false;
    if (o.contains("token")) {
        if (!MissionProtocol::validHash(o.value("token")) || o.value("task_id").toString() != id) return false;
        if (o.contains("outcome")) {
            if (!oneOf(o.value("outcome"), {"completed", "restored", "manual_inspection"})
                || !o.contains("target_clean") || !o.contains("file_hashes")) return false;
            for (const auto &key : {"target_branch", "task_commit", "current_target_commit", "parent_commit", "delivery_commit"})
                if (!text(o.value(key))) return false;
            if (o.value("outcome") == "manual_inspection" && !text(o.value("reason"))) return false;
        }
    } else if (o.contains("outcome")) {
        const bool completed = o.value("outcome") == "completed" && o.value("status") == "delivered";
        const bool restored = o.value("outcome") == "restored" && o.value("status") == "active";
        if (!(completed || restored) || !text(o.value("target_branch")) || !text(o.value("target_commit"))) return false;
    } else if (!oneOf(o.value("mode"), {"squash", "keep_branch", "patch", "bundle", "abandon"})
        && o.value("status").toString() != "abandoned") return false;
    if (o.contains("mode") && !oneOf(o.value("mode"), {"preview", "squash", "keep_branch", "patch", "bundle", "abandon"})) return false;
    for (const auto &key : {"head_commit", "commit", "target_commit", "target_branch", "branch", "worktree_path", "status", "outcome"})
        if (o.contains(key) && !nullableText(o.value(key))) return false;
    for (const auto &key : {"target_clean", "target_checked_out", "validated"})
        if (o.contains(key) && !o.value(key).isBool()) return false;
    if (o.contains("file_hashes")) {
        if (!o.value("file_hashes").isObject()) return false;
        const auto hashes = o.value("file_hashes").toObject();
        for (auto it = hashes.begin(); it != hashes.end(); ++it) if (it.key().isEmpty() || !MissionProtocol::validHash(it.value())) return false;
    }
    for (const auto &key : {"patch", "bundle", "manifest"}) if (o.contains(key) && !o.value(key).isObject()) return false;
    return true;
}
}

const QStringList &MissionProtocol::selectableSkillStages() {
    static const QStringList stages{"root_cause_analysis", "impact_test_analysis"};
    return stages;
}
bool MissionProtocol::validId(const QString &id) {
    static const QRegularExpression p("^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$");
    return p.match(id).hasMatch();
}
bool MissionProtocol::validHash(const QJsonValue &v) {
    static const QRegularExpression p("^[0-9a-f]{64}$");
    return v.isString() && p.match(v.toString()).hasMatch();
}
bool MissionProtocol::validRevision(const QJsonValue &v) { return integer(v, 1); }
bool MissionProtocol::validState(const QString &s) {
    static const QSet<QString> states{"pending", "ready", "running", "awaiting_human", "succeeded", "failed", "interrupted", "retryable", "skipped", "cancelled", "completed"};
    return states.contains(s);
}
bool MissionProtocol::terminal(const QString &s) {
    return QSet<QString>{"succeeded", "completed", "failed", "cancelled", "skipped"}.contains(s);
}
bool MissionProtocol::validMission(const QJsonObject &o) {
    const auto id = o.value("task_id").toString();
    if (!validId(id) || !validState(o.value("status").toString()) || !validRevision(o.value("current_revision"))
        || !text(o.value("graph_id")) || !integer(o.value("graph_version"), 1)
        || !stamp(o.value("created_at")) || !stamp(o.value("updated_at"))
        || (!o.value("finished_at").isNull() && !stamp(o.value("finished_at")))
        || !o.value("recovery_required").isBool() || !review(o.value("review"), id, o.value("current_revision").toInteger())) return false;
    for (const auto &key : {"repository_path", "request", "task_type", "orchestration_mode", "base_ref", "toolchain_profile"})
        if (!text(o.value(key))) return false;
    if (!optional(o, "use_rag", [](const QJsonValue &v) { return v.isBool(); })
        || !optional(o, "mcp_server_ids", serverIds) || !optional(o, "tool_context", toolContext)
        || !optional(o, "project_context", projectContext)) return false;
    return o.value("last_event_id").isNull() || (o.value("last_event_id").isString() && Protocol::sequence(o.value("last_event_id").toString(), id) > 0);
}
bool MissionProtocol::validMissionPage(const QJsonObject &o) {
    if (!objects(o.value("items")) || !integer(o.value("total")) || !nullableText(o.value("next_cursor"))) return false;
    QSet<QString> ids;
    for (const auto &item : o.value("items").toArray()) {
        const auto m = item.toObject(); const auto id = m.value("task_id").toString();
        if (!validId(id) || ids.contains(id) || !validState(m.value("status").toString())
            || !validRevision(m.value("current_revision")) || !stamp(m.value("created_at")) || !stamp(m.value("updated_at"))
            || (!m.value("finished_at").isNull() && !stamp(m.value("finished_at")))
            || !m.value("recovery_required").isBool()) return false;
        for (const auto &key : {"repository_path", "request", "task_type", "orchestration_mode"})
            if (!text(m.value(key))) return false;
        ids.insert(id);
    }
    return o.value("total").toInteger() >= ids.size();
}
bool MissionProtocol::validGraph(const QJsonObject &o) {
    if (!validId(o.value("task_id").toString()) || !text(o.value("graph_id")) || !integer(o.value("graph_version"), 1)
        || !validHash(o.value("definition_hash")) || !validState(o.value("status").toString())
        || !validRevision(o.value("current_revision")) || !objects(o.value("nodes")) || !o.value("definition").isObject()) return false;
    QSet<QString> ids;
    QHash<QString, QJsonValue> nodeTypes;
    for (const auto &v : o.value("nodes").toArray()) {
        const auto n = v.toObject(); const auto id = n.value("node_id").toString();
        if (id.isEmpty() || ids.contains(id) || !nodeType(n.value("node_type")) || !validState(n.value("status").toString())
            || !integer(n.value("attempt")) || !result(n.value("result")) || !optional(n, "retry_actions", retryActions)) return false;
        const auto action = n.value("pending_action");
        if (!action.isUndefined() && !action.isNull() && !oneOf(action, {"execution", "scope_expansion"}))
            return false;
        ids.insert(id);
        nodeTypes.insert(id, n.value("node_type"));
    }
    const auto d = o.value("definition").toObject();
    if (d.value("graph_id") != o.value("graph_id") || d.value("version") != o.value("graph_version")
        || !objects(d.value("nodes")) || !objects(d.value("edges"))) return false;
    QSet<QString> definitions;
    for (const auto &v : d.value("nodes").toArray()) {
        const auto n = v.toObject(); const auto id = n.value("node_id").toString();
        if (!ids.contains(id) || definitions.contains(id) || nodeTypes.value(id) != n.value("node_type") || !nodeType(n.value("node_type")) || !text(n.value("handler"))
            || !strings(n.value("dependencies")) || !nullableText(n.value("agent_id")) || !n.value("settings").isObject()
            || (!n.value("agent_definition_hash").isNull() && !validHash(n.value("agent_definition_hash")))) return false;
        definitions.insert(id);
        for (const auto &dep : n.value("dependencies").toArray()) if (!ids.contains(dep.toString()) || dep.toString() == id) return false;
    }
    for (const auto &v : d.value("edges").toArray()) {
        const auto e = v.toObject(); const auto c = e.value("condition").toObject();
        if (!ids.contains(e.value("source").toString()) || !ids.contains(e.value("target").toString())
            || !e.value("condition").isObject() || !nullableText(c.value("route")) || !strings(c.value("statuses"))) return false;
        for (const auto &s : c.value("statuses").toArray()) if (!validState(s.toString())) return false;
    }
    return definitions == ids;
}
bool MissionProtocol::validArtifact(const QJsonObject &o) {
    return validArtifactEnvelope(o) && validArtifactContent(o, false);
}
bool MissionProtocol::validArtifacts(const QJsonObject &o) {
    const auto id = o.value("task_id").toString();
    return validId(id) && artifactList(o.value("items"), id);
}
bool MissionProtocol::validDiff(const QJsonObject &o) {
    const auto id = o.value("task_id").toString();
    return validId(id) && text(o.value("patch"), true) && artifactList(o.value("change_sets"), id, "ChangeSet");
}
bool MissionProtocol::validValidation(const QJsonObject &o) {
    const auto id = o.value("task_id").toString();
    if (!validId(id) || !artifactList(o.value("items"), id, "ValidationReport")) return false;
    const auto items = o.value("items").toArray();
    // Older candidate reports remain available during a successor's validation.
    return o.value("latest").isNull() || items.contains(o.value("latest"));
}
bool MissionProtocol::validEvent(const QJsonObject &o, const QString &event, const QString &id) {
    static const QRegularExpression p("^(task|node|artifact|approval|tool|model|validation|workspace|security)\\.[a-z][a-z0-9_.]{0,95}$");
    if (!validId(id) || o.value("task_id").toString() != id || o.value("event_type").toString() != event
        || !p.match(event).hasMatch() || !validRevision(o.value("task_revision")) || !stamp(o.value("timestamp"))
        || !text(o.value("event_id")) || Protocol::sequence(o.value("event_id").toString(), id) < 1
        || !nullableText(o.value("node_id")) || !nullableText(o.value("actor")) || !o.value("data").isObject()) return false;
    const auto d = o.value("data").toObject();
    if (event == "workspace.file_changed")
        return text(o.value("node_id")) && only(d, {"path", "attempt", "after_sha256"})
            && text(d.value("path")) && integer(d.value("attempt"), 1)
            && (d.value("after_sha256").isNull() || validHash(d.value("after_sha256")));
    if (d.contains("state") && !validState(d.value("state").toString())) return false;
    for (const auto &key : {"duration_ms", "model_calls", "tool_calls", "total_tokens", "input_tokens", "output_tokens", "attempt"})
        if (d.contains(key) && !integer(d.value(key))) return false;
    return (!d.contains("metrics") || (d.value("metrics").isObject() && metrics(d.value("metrics").toObject())))
        && (!d.contains("artifact_ids") || strings(d.value("artifact_ids")));
}
bool MissionProtocol::validCmakeSourceDir(const QJsonValue &value) {
    if (!value.isString()) return false;
    const auto path = value.toString();
    if (path == ".") return true;
    static const QRegularExpression forbidden(QStringLiteral("[\\\\:*?\"<>|\\x00-\\x1f\\x7f]"));
    static const QRegularExpression reserved(QStringLiteral("^(?:con|prn|aux|nul|conin\\$|conout\\$|com[1-9]|lpt[1-9])$"),
                                              QRegularExpression::CaseInsensitiveOption);
    if (!path.isValidUtf16() || path.toUcs4().size() > 4096 || path.contains(forbidden)) return false;
    for (const auto &part : path.split('/')) {
        if (part.isEmpty() || part.endsWith('.') || part.endsWith(' ') || part.compare(".git", Qt::CaseInsensitive) == 0
            || reserved.match(part.section('.', 0, 0)).hasMatch()) return false;
    }
    return true;
}

bool MissionProtocol::validResponse(const QString &op, const QString &id, const QJsonObject &o) {
    if (op == "mission.changes/file") {
        const bool full = o.value("availability") == "full";
        if ((!full && o.value("availability") != "historical_patch_only")
            || !text(o.value("path")) || !text(o.value("comparison_id"))
            || !oneOf(o.value("change_type"), {"added", "deleted", "modified"})
            || !nullableAnyText(o.value("unified_diff"))) return false;
        for (const auto &key : {"before", "after"}) {
            const auto side = o.value(key).toObject();
            if (!side.value("exists").isBool()) return false;
            if (side.value("exists").toBool()) {
                if (!validHash(side.value("sha256")) || !(full ? side.value("text").isString() : nullableAnyText(side.value("text"))))
                    return false;
            } else if (!side.value("sha256").isNull() || !side.value("text").isNull()) return false;
        }
        return true;
    }
    if (op == "mission.recommendations") return recommendations(o.value("recommendations"));
    if (op == "mission.discard_preview") return o.value("discarded").isBool() && o.value("discarded").toBool();
    if (op == "mission.preview") {
        const auto initialization = o.value("initialization");
        if (!initialization.isUndefined() && !initialization.isNull()
            && (!initialization.isObject() || !initializationPreview(initialization.toObject()))) return false;
        const bool firstCommit = !initialization.toObject().value("operations").toArray().isEmpty();
        if (!text(o.value("base_commit"), firstCommit) || !text(o.value("source_head"), firstCommit)
            || !strings(o.value("baseline_paths")) || !strings(o.value("changed_files"))
            || !o.value("patch").isString()) return false;
        const bool ready = validHash(o.value("preview_token")) && o.value("build").isObject();
        const auto build = o.value("build").toObject();
        if (build.value("source") == "unresolved") {
            const auto error = build.value("error").toObject();
            if (error.value("code") != "preset_invalid" || !validCmakeSourceDir(error.value("path"))
                || error.value("path") == "." || !text(error.value("message"))
                || !validHash(error.value("file_sha256"))) return false;
        }
        if (!o.contains("cmake_source_dir") && !o.contains("cmake_source_candidates")) return ready;
        if (!o.value("cmake_source_candidates").isArray()) return false;
        QSet<QString> choices;
        for (const auto &entry : o.value("cmake_source_candidates").toArray()) {
            if (!validCmakeSourceDir(entry) || choices.contains(entry.toString())) return false;
            choices.insert(entry.toString());
        }
        if (o.value("cmake_source_dir").isNull())
            return choices.size() > 1 && o.value("preview_token").isNull() && o.value("build").isNull();
        return ready && validCmakeSourceDir(o.value("cmake_source_dir"))
            && choices.contains(o.value("cmake_source_dir").toString());
    }
    if (op == "mission.list") return validMissionPage(o);
    if (op == "mission.resume" || op == "mission.delivery") {
        if (!o.value("mission").isObject() || !validMission(o.value("mission").toObject())
            || o.value("mission").toObject().value("task_id").toString() != id) return false;
        return op == "mission.resume" ? recovery(o.value("recovery"), id, o.value("mission").toObject().value("current_revision").toInteger())
                                      : delivery(o.value("delivery"), id);
    }
    if (op != "mission.create" && o.value("task_id").toString() != id) return false;
    if (op == "mission.delete") return o.value("deleted").toBool();
    if (op == "mission.changes" || op == "mission.changes/decision" || op == "mission.changes/revalidate"
        || op == "mission.changes/revise") {
        if (op != "mission.changes" && o.value("scope") != "task") return false;
        if (!validHash(o.value("candidate_id"))
            || !oneOf(o.value("candidate_status"), {"original", "applying", "validating", "failed", "ready", "empty",
                                                     "interrupted", "editing", "edit_failed", "awaiting_scope"})
            || (o.value("candidate_status") == "ready" && !validId(o.value("bundle_id").toString()))) return false;
        if (o.contains("can_revise") && !o.value("can_revise").isBool()) return false;
        if (o.value("candidate_status") == "awaiting_scope" && !text(o.value("pending_scope_node"))) return false;
        if (!optional(o, "feedback_history", objects)) return false;
        for (const auto &entry : o.value("feedback_history").toArray()) {
            const auto feedback = entry.toObject();
            if (feedback.value("task_id") != id || !integer(feedback.value("number"), 1)
                || !text(feedback.value("selected_text")) || !changeFeedback(feedback)) return false;
        }
        for (const auto &key : {"can_keep", "can_undo", "undo_busy", "undo_pending", "empty_candidate"})
            if (!o.value(key).isBool()) return false;
        if (!text(o.value("comparison_id")) || !o.value("files").isArray()) return false;
        QSet<QString> paths;
        for (const auto &entry : o.value("files").toArray()) {
            const auto file = entry.toObject();
            const auto path = file.value("path").toString();
            if (path.isEmpty() || paths.contains(path) || !validHash(file.value("version_id"))
                || !file.value("kept").isBool() || !oneOf(file.value("change_type"), {"added", "deleted", "modified"}))
                return false;
            for (const auto &key : {"before_sha256", "after_sha256"})
                if (!file.value(key).isNull() && !validHash(file.value(key))) return false;
            paths.insert(path);
        }
        return true;
    }
    if (op == "mission.graph") return validGraph(o);
    if (op == "mission.skills") return missionSkills(o);
    if (op == "mission.scope-expansion") return scopeExpansion(o);
    if (op == "mission.artifacts") return validArtifacts(o);
    if (op == "mission.artifact") return validArtifact(o);
    if (op == "mission.diff") return validDiff(o);
    if (op == "mission.validation") return validValidation(o);
    return validMission(o);
}
bool MissionProtocol::validRequest(const QString &op, const QJsonObject &o) {
    if (op == "mission.changes/revise")
        return only(o, {"candidate_id", "version_id", "path", "start_line", "start_column",
                        "end_line", "end_column", "requirement"}) && changeFeedback(o);
    if (op == "mission.changes/revalidate")
        return only(o, {"candidate_id"}) && validHash(o.value("candidate_id"));
    if (op == "mission.changes/decision") {
        if (!oneOf(o.value("action"), {"keep", "undo"})) return false;
        if (o.contains("path"))
            return only(o, {"action", "path", "version_id"}) && text(o.value("path")) && validHash(o.value("version_id"));
        return only(o, {"action", "candidate_id"}) && validHash(o.value("candidate_id"));
    }
    if (op == "mission.changes" || op == "mission.changes/file") {
        const bool scope = (o.value("scope") == "task" && !o.contains("node_id") && !o.contains("attempt"))
            || (o.value("scope") == "node" && text(o.value("node_id")) && integer(o.value("attempt"), 1));
        return scope && (op == "mission.changes" || (text(o.value("path")) && text(o.value("comparison_id"))));
    }
    if (op == "mission.recommendations") return recommendationRequest(o);
    if (op == "mission.list") return only(o, {"before", "repository_path", "status"})
        && o.value("before").isString() && o.value("repository_path").isString()
        && o.value("status").isString() && (o.value("status").toString().isEmpty() || validState(o.value("status").toString()));
    if (op == "mission.discard_preview") return only(o, {"preview_token"}) && validHash(o.value("preview_token"));
    if (op == "mission.preview") return only(o, {"repository_path", "base_ref", "baseline_paths", "configure_preset", "build_preset", "test_preset", "cmake_source_dir"})
        && text(o.value("repository_path")) && (!o.contains("base_ref") || text(o.value("base_ref")))
        && (!o.contains("baseline_paths") || strings(o.value("baseline_paths")))
        && (!o.contains("cmake_source_dir") || o.value("cmake_source_dir").isNull() || validCmakeSourceDir(o.value("cmake_source_dir")))
        && (!o.contains("configure_preset") || text(o.value("configure_preset")))
        && (!o.contains("build_preset") || text(o.value("build_preset")))
        && (!o.contains("test_preset") || text(o.value("test_preset")));
    if (op == "mission.create") return validCreateMissionRequest(o);
    if (op == "mission.get" || op == "mission.graph" || op == "mission.skills" || op == "mission.scope-expansion"
        || op == "mission.artifacts" || op == "mission.diff" || op == "mission.validation") return o.isEmpty();
    if (op == "mission.artifact") return only(o, {"artifact_id"}) && validId(o.value("artifact_id").toString());
    if (!validRevision(o.value("expected_revision"))) return false;
    if (op == "mission.approve") return only(o, {"expected_revision", "approval_type", "task_spec_hash", "plan_hash", "scope_hash", "decision"})
        && (!o.contains("approval_type") || oneOf(o.value("approval_type"), {"execution", "scope_expansion"}))
        && validHash(o.value("task_spec_hash")) && validHash(o.value("plan_hash")) && validHash(o.value("scope_hash"))
        && oneOf(o.value("decision"), {"approved", "rejected"});
    if (op == "mission.cancel" || op == "mission.delete") return only(o, {"expected_revision"});
    if (op == "mission.retry") {
        static const QRegularExpression p("^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$");
        return only(o, {"expected_revision", "node_id"}) && (!o.contains("node_id") || (text(o.value("node_id")) && p.match(o.value("node_id").toString()).hasMatch()));
    }
    if (op == "mission.resume") return only(o, {"expected_revision", "recovery_token"}) && optional(o, "recovery_token", validHash);
    if (op == "mission.delivery") return only(o, {"expected_revision", "mode", "token", "target_branch"})
        && (!o.contains("mode") || oneOf(o.value("mode"), {"preview", "squash", "keep_branch", "patch", "bundle", "abandon", "recover"}))
        && optional(o, "token", validHash) && (!o.contains("target_branch") || text(o.value("target_branch")));
    return false;
}
bool MissionProtocol::validError(const QJsonObject &o, const QString &id) {
    if (!o.value("error").isObject()) return false;
    const auto e = o.value("error").toObject();
    return text(e.value("code")) && text(e.value("message")) && objects(e.value("details"))
        && (e.value("task_id").isNull() || (text(e.value("task_id")) && (id.isEmpty() || e.value("task_id").toString() == id)));
}
bool MissionProtocol::staleError(const QString &code) {
    return QSet<QString>{"revision_conflict", "mission_revision_conflict", "approval_conflict", "mission_approval_conflict", "approval_stale", "recovery_conflict", "recovery_stale", "delivery_changed"}.contains(code);
}
QString MissionProtocol::errorMessage(const QString &code, int status) {
    if (code == "skill_selection_changed") return "所选技能已升级或停用，请重新预览，核对技能选择和基线后确认提交。";
    if (code == "invalid_skill_selection") return QStringLiteral("请选择至多 %1 项不同的技能，并核对推荐版本及哈希。").arg(MaxSelectedSkills);
    if (code == "skill_snapshot_invalid") return "任务冻结的技能数据缺失或校验失败，请检查任务历史及数据库备份。";
    if (code == "skill_route_denied") return "分析节点的主备模型路由与所选技能的传输范围不符。";
    if (code == "skill_stage_unavailable") return "当前工作流未启用所选技能的分析阶段。";
    if (code == "skill_budget_exceeded") return "所选技能超出分析节点的输入预算，请减少所选内容。";
    if (code == "mission_cancel_required") return "请先取消任务，再放弃隔离工作区。";
    if (code == "delivery_recovery") return "请检查工作区状态；如有中断的压缩合并，可在交付方式中选择“核验中断的合并”。";
    if (staleError(code)) return "任务版本或审批内容已变化，请刷新并重新审阅后提交。旧审批不会自动重试。";
    if (code == "invalid_response") return "后端响应格式无效，请刷新任务；已发送的操作可能已经执行。";
    if (code == "invalid_request" || code == "invalid_task_id") return "任务请求无效，请检查任务标识、版本和必填内容。";
    if (code == "response_limit") return "响应超过 64 MiB 上限，请缩小查询范围。";
    if (code == "network_error") return "连接后端失败或响应不完整；请刷新任务状态后再决定是否重试。";
    if (code == "request_cancelled") return "请求已取消。";
    if (code == "unknown_mission" || code == "unknown_graph" || status == 404) return "任务或产物不存在，请检查任务标识并刷新状态。";
    if (status == 403) return "操作被权限或安全策略拒绝，请检查审批和允许范围。";
    if (code == "recovery_required" || code == "recovery_stale") return "任务需要恢复确认，请先刷新并检查恢复预览。";
    if (code == "mission_frozen_config_missing") return "该历史任务缺少冻结的源码基线或构建配置，无法安全恢复。请重新创建任务并审批执行方案；历史记录仍可查看。";
    if (code == "build_selection_changed") return "冻结的预设文件、构建配置或工具身份已变化，当前任务无法继续执行或恢复。请重新创建任务并审批执行方案；历史记录仍可查看。";
    if (code == "graph_definition") return "任务冻结流程已变化，请重新创建任务并审批执行方案；历史记录仍可查看。";
    if (status == 409) return "任务状态已变化，当前操作无法执行，请刷新后检查。";
    if (status == 429 || code == "task_capacity") return "后端繁忙，请稍后刷新。";
    if (status == 503 || code == "mission_unavailable") return "任务服务暂不可用，请检查后端配置并稍后刷新。";
    if (status == 422 || status == 400 || status == 413 || status == 415) return "后端拒绝了请求，请检查输入和当前任务版本。";
    return "任务请求失败，请刷新状态并检查后端日志。";
}
QUrl MissionProtocol::endpoint(const QUrl &base, const QString &path) {
    auto url = base; url.setPath("/api/v2/missions" + path); return url;
}
