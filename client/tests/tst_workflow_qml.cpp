#include "ClientUi.h"
#include "controllers/ConversationController.h"
#include "controllers/TaskController.h"
#include "controllers/McpController.h"
#include "controllers/RagController.h"
#include "controllers/RuntimeConfigController.h"
#include "controllers/MissionController.h"
#include "HttpFixture.h"
#include "ChatAdmissionFixture.h"
#include <QClipboard>
#include <QFile>
#include <QFileInfo>
#include <QDir>
#include <QCryptographicHash>
#include <QFontDatabase>
#include <QGuiApplication>
#include <QJsonDocument>
#include <QJSValue>
#include <QQmlApplicationEngine>
#include <QQmlExpression>
#include <QQuickItem>
#include <QQuickWindow>
#include <QSaveFile>
#include <QScopeGuard>
#include <QTemporaryDir>
#include <QThread>
#include <QUrlQuery>
#include <QtTest>
#include <algorithm>
#include <functional>

namespace {
int runtimeConfigFixture()
{
    QFile input; if (!input.open(stdin, QIODevice::ReadOnly)) return 3;
    const auto request = QJsonDocument::fromJson(input.readAll()).object();
    const auto action = request.value("action").toString();
    const auto path = QCoreApplication::arguments().last();
    auto fields = QJsonObject{{"base_url", "http://127.0.0.1:1/v1"}, {"port", 8765},
        {"chat_model", "fixture-chat"}, {"task_model", "fixture-task"}, {"review_model", "fixture-review"},
        {"summary_model", "fixture-summary"}, {"task_model_family", "writer"}, {"review_model_family", "reviewer"},
        {"cloud_model_allowed", false}, {"embedding_enabled", false}};
    QFile previous(path);
    bool configured = previous.exists();
    if (previous.open(QIODevice::ReadOnly)) fields = QJsonDocument::fromJson(previous.readAll()).object();
    previous.close();
    bool ok = true;
    if (action == "save") {
        const auto proposed = request.value("fields").toObject();
        ok = proposed.value("task_model") != "reject" && request.value("api_key") == "private-pipe-key";
        if (ok) {
            QSaveFile saved(path); if (!saved.open(QIODevice::WriteOnly)) return 4;
            saved.write(QJsonDocument(proposed).toJson()); if (!saved.commit()) return 5;
            fields = proposed; configured = true;
        }
    }
    QThread::msleep(80);
    const QJsonObject result{{"ok", ok}, {"configured", configured}, {"fields", fields},
        {"has_api_key", configured}, {"has_embedding_key", false}, {"config_revision", "fixture-revision"},
        {"restart_required", configured}, {"restart_allowed", configured}, {"active_count", 0},
        {"notice", ok ? "配置已保存，受控重启后生效。" : "任务模型配置无效，旧配置保留。"},
        {"errors", ok ? QJsonArray{} : QJsonArray{QJsonObject{{"purpose", "task"}, {"code", "llm_config"}, {"message", "任务模型配置无效"}}}}};
    QFile output; if (!output.open(stdout, QIODevice::WriteOnly)) return 6;
    output.write(QJsonDocument(result).toJson(QJsonDocument::Compact)); output.flush(); return 0;
}
const QString MissionId = "10000000-0000-4000-a000-000000000001";
const QString McpId = "20000000-0000-4000-a000-000000000001";
const QString Validation0 = "10000000-0000-4000-a000-000000000005";
const QString Validation1 = "10000000-0000-4000-a000-000000000015";

QJsonObject verifiedBuildRepair(const QString &plan) {
    QJsonArray commands;
    for (const auto phase : {"cmake_configure", "cmake_build", "ctest_inventory", "run_tests"})
        commands.append(QJsonObject{{"phase",phase},{"executed",true},{"exit_code",0},{"log_artifact_id",Validation0},
                                    {"output_summary","Completed"}});
    return {{"status","passed"},{"summary","CTest passed"},{"commands",commands},{"approved_plan_hash",plan},
        {"head_commit",QString(40,'c')},{"patch_sha256",QString(64,'d')},
        {"selection", QJsonObject{{"generator","Ninja"},{"cmake_source_dir","client"},{"test_preset","unit"}}},
        {"tests", QJsonObject{{"names",QJsonArray{"public","dynamic"}},{"passed",2},{"failed",0},{"skipped",0}}}};
}

QJsonObject fixtureJson(const QString &path)
{
    QFile file(QString(FORGEPILOT_SOURCE_DIR) + '/' + path);
    if (!file.open(QIODevice::ReadOnly)) qFatal("Cannot open workflow fixture");
    const auto document = QJsonDocument::fromJson(file.readAll());
    if (!document.isObject()) qFatal("Invalid workflow fixture JSON");
    return document.object();
}

bool showsText(QQuickItem *item, const QString &text)
{
    if (!item || !item->isVisible()) return false;
    if (item->property("text").toString().contains(text)) return true;
    for (auto *child : item->childItems())
        if (showsText(child, text)) return true;
    return false;
}

QJsonObject nodeResult(const QJsonArray &artifacts, const QString &route = {})
{
    return {{"status", "succeeded"}, {"output_artifact_ids", artifacts},
        {"decision_summary", "Fixture node completed"},
        {"next_route", route.isEmpty() ? QJsonValue::Null : QJsonValue(route)},
        {"retryable", false}, {"failure_kind", QJsonValue::Null}, {"error_summary", QJsonValue::Null},
        {"metrics", QJsonObject{{"duration_ms", 12}, {"model_calls", 1}, {"tool_calls", 2}, {"total_tokens", 30}}}};
}

QJsonObject reviewDetail(const QString &path, const QString &before, const QString &after)
{
    auto version = [](const QString &text) {
        QJsonValue hash, body;
        if (!text.isNull()) {
            hash = QString::fromLatin1(QCryptographicHash::hash(text.toUtf8(), QCryptographicHash::Sha256).toHex());
            body = text;
        }
        return QJsonObject{{"exists", !text.isNull()}, {"sha256", hash}, {"text", body}};
    };
    return {{"path", path}, {"change_type", before.isNull() ? "added" : after.isNull() ? "deleted" : "modified"},
        {"before", version(before)}, {"after", version(after)}, {"availability", "full"}, {"unified_diff", QJsonValue::Null}};
}

QJsonObject historicalPatch(const QString &path)
{
    auto patch = reviewDetail(path, "old", "new");
    auto before = patch.value("before").toObject();
    before["text"] = QJsonValue::Null;
    patch["before"] = before;
    patch["availability"] = "historical_patch_only";
    patch["unified_diff"] = "@@ -1 +1 @@\n-old\n+new";
    return patch;
}

// Real HTTP, MissionController, GraphModel and ArtifactModel projections are used.
// Only the backend is a deterministic local fixture; no model or Git command runs.
struct Fixture {
    Source source;
    QJsonObject mission = fixtureJson("protocol/examples.json").value("mission_query_response").toObject();
    QJsonArray nodes, definitions;
    QJsonObject artifacts = fixtureJson("client/tests/fixtures/mission_artifacts.json");
    QList<Request> streams;
    QList<QJsonObject> creates, approvals, deliveries;
    int previewCount = 0;
    Request pendingConfirmation;
    QJsonArray reviewDetails{reviewDetail("src/window.cpp", "old", "new")};
    QJsonArray feedbackHistory;
    QString reviewVersion = QString(64, 'a');
    QSet<QString> keptPaths;
    QString candidateStatus = "original";
    bool undoPending = false;
    std::function<bool(const Request &)> intercept;

    Fixture()
    {
        const QList<QPair<QString, QString>> ids{
            {"draft_task_spec", "agent"}, {"analyst_fanout", "parallel_fanout"},
            {"root_cause_analysis", "agent"}, {"impact_test_analysis", "agent"},
            {"join_evidence", "join"}, {"generate_plan", "agent"},
            {"execution_approval", "human_gate"}, {"baseline_capture", "deterministic"},
            {"implementer", "agent"}, {"validation_0", "deterministic"},
            {"reviewer_0", "agent"}, {"repair_1", "agent"},
            {"validation_1", "deterministic"}, {"reviewer_1", "agent"},
            {"repair_2", "agent"}, {"validation_2", "deterministic"}, {"reviewer_2", "agent"},
            {"repair_3", "agent"}, {"validation_3", "deterministic"}, {"reviewer_3", "agent"},
            {"delivery_bundle", "delivery"}};
        QString previous;
        for (const auto &[id, type] : ids) {
            const auto agent = type == "agent" ? QJsonValue(id + ".v1") : QJsonValue::Null;
            definitions.append(QJsonObject{{"node_id", id}, {"node_type", type}, {"handler", id},
                {"dependencies", previous.isEmpty() ? QJsonArray{} : QJsonArray{previous}},
                {"agent_id", agent}, {"agent_definition_hash", QJsonValue::Null}, {"settings", QJsonObject{}}});
            nodes.append(QJsonObject{{"node_id", id}, {"node_type", type}, {"status", "pending"},
                {"attempt", 1}, {"result", QJsonValue::Null}});
            previous = id;
        }
        QJsonArray projected;
        QHash<QString, QString> producers{{"TaskSpec", "draft_task_spec"}, {"EvidenceBundle", "root_cause_analysis"},
            {"ExecutionPlan", "generate_plan"}, {"ChangeSet", "implementer"},
            {"ValidationReport", "validation_0"}, {"ReviewReport", "reviewer_0"}, {"DeliveryBundle", "delivery_bundle"}};
        for (const auto &value : artifacts.value("items").toArray()) {
            auto artifact = value.toObject();
            const auto producer = producers.value(artifact.value("artifact_type").toString());
            artifact["producer_node"] = producer;
            projected.append(artifact);
            setOutputs(producer, QJsonArray{artifact.value("artifact_id")});
        }
        artifacts["items"] = projected;
        setPhase("running", "implementer");
        source.handle = [this](const Request &request) {
            if (intercept && intercept(request)) return;
            if (request.method == "GET" && request.path.startsWith("/api/v2/missions?")) {
                const QJsonArray items = creates.isEmpty() ? QJsonArray{} : QJsonArray{mission};
                Source::json(request, {{"items", items}, {"total", items.size()}, {"next_cursor", QJsonValue::Null}});
            } else if (request.path == "/api/v1/mcp/servers") {
                Source::json(request, {{"disabled", false}, {"items", QJsonArray{
                    QJsonObject{{"server_id", McpId}, {"name", "本地资料"}, {"revision", 1}, {"enabled", true}, {"selected_tool_count", 1}},
                    QJsonObject{{"server_id", Validation0}, {"name", "仅聊天"}, {"revision", 1}, {"enabled", true}, {"selected_tool_count", 1}},
                    QJsonObject{{"server_id", Validation1}, {"name", "缺少只读声明"}, {"revision", 1}, {"enabled", true}, {"selected_tool_count", 1}}}}});
            } else if (request.path.startsWith("/api/v1/mcp/servers/")) {
                const auto serverId = QString::fromUtf8(request.path.mid(QByteArray("/api/v1/mcp/servers/").size()));
                const bool task = serverId != Validation0;
                Source::json(request, {{"server_id", serverId}, {"name", serverId == McpId ? "本地资料" : "其他服务"},
                    {"revision", 1}, {"enabled", true}, {"effect", "read"}, {"modes", task ? QJsonArray{"task"} : QJsonArray{"chat"}},
                    {"selected_tools", QJsonArray{"lookup"}}, {"tools", QJsonArray{
                        QJsonObject{{"name", "lookup"}, {"compatible", true}, {"annotations", QJsonObject{{"readOnlyHint", serverId != Validation1}, {"destructiveHint", false}}}},
                        QJsonObject{{"name", "write"}, {"compatible", false}, {"annotations", QJsonObject{{"readOnlyHint", false}}}}}}});
            } else if (request.path.startsWith("/api/v1/")) {
                Source::json(request, {{"items", QJsonArray{}}, {"total", 0}, {"next_cursor", QJsonValue::Null}});
            } else if (request.path == "/api/v2/skills/recommendations" && request.method == "POST") {
                Source::json(request, {{"recommendations", QJsonArray{}}});
            } else if (request.path.endsWith("/skills") && request.method == "GET") {
                Source::json(request, {{"task_id", MissionId}, {"selected_skills", QJsonArray{}}, {"injections", QJsonArray{}}});
            } else if (request.path == "/api/v2/missions/preview" && request.method == "POST") {
                const auto paths = request.body.value("baseline_paths").toArray();
                const auto token = QString::number(++previewCount, 16).rightJustified(64, '0');
                Source::json(request, {{"preview_token", token}, {"base_commit", QString(40, 'a')},
                    {"source_head", QString(40, 'a')}, {"baseline_paths", paths}, {"changed_files", QJsonArray{"main.cpp"}},
                    {"patch", paths.isEmpty() ? "" : "--- a/main.cpp\n+++ b/main.cpp\n@@ -1 +1 @@\n-old\n+selected\n"},
                    {"build", QJsonObject{{"source", "default"}, {"note", "受控构建目录"}}}});
            } else if (request.path.startsWith("/api/v2/missions/previews/") && request.method == "DELETE") {
                Source::json(request, {{"discarded", true}});
            } else if (request.path == "/api/v2/missions" && request.method == "POST") {
                creates.append(request.body);
                mission["request"] = request.body.value("request");
                mission["repository_path"] = request.body.value("repository_path");
                mission["use_rag"] = request.body.value("use_rag").toBool();
                mission["mcp_server_ids"] = request.body.value("mcp_server_ids").toArray();
                const bool selected = !mission["mcp_server_ids"].toArray().isEmpty();
                mission["tool_context"] = QJsonObject{
                    {"rag", QJsonObject{{"requested", mission["use_rag"]}, {"enabled", mission["use_rag"]}, {"used", mission["use_rag"]},
                        {"fallback_reasons", mission["use_rag"].toBool() ? QJsonArray{"vector_unavailable"} : QJsonArray{}}}},
                    {"clangd", QJsonObject{{"enabled", false}, {"used", false}, {"fallback_reasons", QJsonArray{"clangd_unavailable"}}}},
                    {"mcp", QJsonObject{{"server_ids", mission["mcp_server_ids"]}, {"used", selected}, {"fallback_reasons", QJsonArray{}},
                        {"servers", selected ? QJsonArray{QJsonObject{{"server_id", McpId}, {"name", "本地资料"}, {"tools", QJsonArray{"lookup"}}}} : QJsonArray{}}}}};
                Source::json(request, mission, 202);
            } else if (request.path.endsWith("/events")) {
                streams.append(request);
                Source::stream(request, ": fixture ready\n\n", false);
            } else if (request.path.endsWith("/graph")) Source::json(request, graph());
            else if (request.path.endsWith("/artifacts")) Source::json(request, artifacts);
            else if (request.path.contains("/changes")) serveReview(request);
            else if (request.path.endsWith("/diff")) {
                QJsonArray changes;
                for (const auto &a : artifacts.value("items").toArray())
                    if (a.toObject().value("artifact_type") == "ChangeSet") changes.append(a);
                Source::json(request, {{"task_id", MissionId}, {"patch", ""}, {"change_sets", changes}});
            } else if (request.path.endsWith("/validation")) {
                QJsonArray reports;
                for (const auto &a : artifacts.value("items").toArray())
                    if (a.toObject().value("artifact_type") == "ValidationReport") reports.append(a);
                Source::json(request, {{"task_id", MissionId}, {"items", reports},
                    {"latest", reports.isEmpty() ? QJsonValue::Null : reports.last()}});
            } else if (request.path.endsWith("/approvals") && request.method == "POST") {
                approvals.append(request.body);
                setPhase("running", "baseline_capture", revision() + 1);
                Source::json(request, mission, 202);
            } else if (request.path.endsWith("/delivery") && request.method == "POST") {
                deliveries.append(request.body);
                if (request.body.contains("token")) { pendingConfirmation = request; return; }
                setPhase("succeeded", "", revision() + 1);
                Source::json(request, {{"mission", mission}, {"delivery", QJsonObject{{"task_id", MissionId},
                    {"token", QString(64, 'f')}, {"mode", "preview"}, {"validated", true}, {"target_clean", true}}}});
            } else Source::json(request, mission);
        };
    }

    void serveReview(const Request &request) const
    {
        const auto url = QUrl::fromEncoded(request.path);
        const QUrlQuery query(url);
        if (url.path().endsWith("/changes/file")) {
            QCOMPARE(query.queryItemValue("comparison_id"), reviewVersion);
            for (const auto value : reviewDetails) {
                auto detail = value.toObject();
                if (detail.value("path") == query.queryItemValue("path", QUrl::FullyDecoded)) {
                    detail["comparison_id"] = reviewVersion;
                    Source::json(request, detail);
                    return;
                }
            }
            QFAIL(qPrintable("Requested a file outside the file list: " + url.toString()));
        }
        QJsonArray files;
        const auto scope = request.method == "POST" ? QStringLiteral("task") : query.queryItemValue("scope");
        const bool node = scope == "node";
        for (const auto value : reviewDetails) {
            const auto detail = value.toObject();
            files.append(QJsonObject{{"path", detail.value("path")}, {"change_type", detail.value("change_type")},
                {"before_sha256", detail.value("before").toObject().value("sha256")},
                {"after_sha256", detail.value("after").toObject().value("sha256")},
                {"kept", !node && keptPaths.contains(detail.value("path").toString())},
                {"version_id", detail.value("after").toObject().value("exists").toBool()
                    ? detail.value("after").toObject().value("sha256") : detail.value("before").toObject().value("sha256")}});
        }
        const bool applying = candidateStatus == "applying";
        const bool busy = mission.value("status") == "running" || candidateStatus == "validating"
            || candidateStatus == "editing" || (applying && !undoPending);
        Source::json(request, {{"files", files}, {"task_id", MissionId}, {"comparison_id", reviewVersion}, {"scope", scope},
            {"candidate_id", reviewVersion}, {"candidate_status", candidateStatus}, {"undo_pending", undoPending},
            {"pending_scope_node", candidateStatus == "awaiting_scope" ? QJsonValue("candidate_1_implementer") : QJsonValue::Null},
            {"bundle_id", candidateStatus == "ready" ? QJsonValue(B) : QJsonValue::Null},
            {"can_keep", !node && !files.isEmpty() && !applying}, {"can_undo", !node && !busy && (undoPending || !files.isEmpty())},
            {"can_revise", !node && !busy && !applying && !files.isEmpty()}, {"feedback_history", feedbackHistory},
            {"undo_busy", busy}, {"empty_candidate", candidateStatus == "empty"},
            {"node_id", node ? QJsonValue(query.queryItemValue("node_id")) : QJsonValue::Null},
            {"attempt", node ? QJsonValue(query.queryItemValue("attempt").toInt()) : QJsonValue::Null}});
    }

    void sendEvent(const QString &kind, const QString &node, const QJsonObject &data = {})
    {
        const QJsonObject event{{"event_id", MissionId + ':' + QString::number(revision())}, {"task_id", MissionId},
            {"task_revision", revision()}, {"timestamp", "2026-11-16T00:00:00Z"}, {"event_type", kind},
            {"node_id", node}, {"actor", "fixture"}, {"data", data}};
        const auto frame = "id: " + event.value("event_id").toString().toUtf8() + "\nevent: " + kind.toUtf8() + "\ndata: "
            + QJsonDocument(event).toJson(QJsonDocument::Compact) + "\n\n";
        QVERIFY(!streams.isEmpty() && streams.last().socket);
        streams.last().socket->write(frame);
        streams.last().socket->flush();
    }

    qint64 revision() const { return mission.value("current_revision").toInteger(); }
    void setOutputs(const QString &nodeId, const QJsonArray &outputs, const QString &route = {})
    {
        for (int i = 0; i < nodes.size(); ++i) {
            auto node = nodes[i].toObject();
            if (node.value("node_id") != nodeId) continue;
            node["result"] = nodeResult(outputs, route); nodes[i] = node; return;
        }
    }
    void setPhase(const QString &status, const QString &activeNode, qint64 nextRevision = 8)
    {
        mission["task_id"] = MissionId;
        mission["graph_id"] = "validated-delivery.v2";
        mission["graph_version"] = 2;
        mission["status"] = status;
        mission["current_revision"] = nextRevision;
        mission["last_event_id"] = MissionId + ':' + QString::number(nextRevision);
        mission["recovery_required"] = false;
        mission["review"] = QJsonValue::Null;
        if (status == "awaiting_human") {
            auto review = fixtureJson("protocol/examples.json").value("mission_query_response").toObject().value("review").toObject();
            for (const auto &a : artifacts.value("items").toArray()) {
                const auto artifact = a.toObject();
                if (artifact.value("artifact_type") == "TaskSpec") {
                    review["task_spec_artifact_id"] = artifact.value("artifact_id");
                    review["task_spec_hash"] = artifact.value("content_sha256");
                }
                if (artifact.value("artifact_type") == "ExecutionPlan") {
                    review["plan_artifact_id"] = artifact.value("artifact_id");
                    review["plan_hash"] = artifact.value("content_sha256");
                }
            }
            review["task_id"] = MissionId; review["revision"] = nextRevision;
            mission["review"] = review;
        }
        bool reachedActive = false;
        for (int i = 0; i < nodes.size(); ++i) {
            auto node = nodes[i].toObject();
            const bool active = node.value("node_id") == activeNode;
            node["status"] = active ? (status == "awaiting_human" ? "awaiting_human" : "running")
                : reachedActive ? "pending" : "succeeded";
            node["attempt"] = node.value("status") == "pending" ? 0 : 1;
            if (active) reachedActive = true;
            nodes[i] = node;
        }
    }
    QJsonObject graph() const
    {
        return {{"task_id", MissionId}, {"graph_id", mission.value("graph_id")}, {"graph_version", 2},
            {"definition_hash", QString(64, 'a')}, {"status", mission.value("status")},
            {"current_revision", mission.value("current_revision")}, {"nodes", nodes},
            {"definition", QJsonObject{{"graph_id", mission.value("graph_id")}, {"version", 2},
                {"nodes", definitions}, {"edges", QJsonArray{}}}}};
    }
    void addSecondValidation()
    {
        auto entries = artifacts.value("items").toArray();
        for (int i = 0; i < entries.size(); ++i) {
            auto first = entries[i].toObject();
            if (first.value("artifact_id") != Validation0) continue;
            auto content = first.value("content").toObject();
            content["summary"] = "Round zero validation result"; first["content"] = content; entries[i] = first;
            auto second = first;
            second["artifact_id"] = Validation1; second["producer_node"] = "validation_1";
            second["created_at"] = "2026-10-27T08:10:00Z";
            content["summary"] = "Round one validation result"; second["content"] = content;
            entries.append(second); break;
        }
        artifacts["items"] = entries;
        setOutputs("validation_0", QJsonArray{Validation0});
        setOutputs("validation_1", QJsonArray{Validation1});
    }
    QJsonObject revisionReport(const QString &type, const QString &id) const
    {
        for (auto item : artifacts.value("items").toArray()) {
            auto report = item.toObject();
            if (report.value("artifact_type") != type) continue;
            report["artifact_id"] = id;
            report["producer_node"] = "recheck";
            return report;
        }
        QTest::qFail("Missing report fixture", __FILE__, __LINE__);
        return {};
    }
};

struct Ui {
    BackendConnection connection;
    TaskController tasks{connection};
    ConversationController conversations{connection,&tasks};
    MissionController missions;
    McpController mcp{connection};
    RagController rag;
    QQmlApplicationEngine engine;
    QQuickWindow *window = nullptr;
    QStringList warnings;

    explicit Ui(Fixture &fixture, int width = 1600, int height = 900, RuntimeConfigController *runtime = nullptr)
        : Ui(fixture.source.url(), width, height, runtime) {}

    explicit Ui(const QUrl &url, int width = 1600, int height = 900, RuntimeConfigController *runtime = nullptr)
    {
        tasks.setBaseUrl(url); missions.setBaseUrl(url);
        QObject::connect(&engine, &QQmlEngine::warnings, &engine, [this](const QList<QQmlError> &errors) {
            for (const auto &error : errors) warnings.append(error.toString());
        });
        engine.setInitialProperties({{"backendConnection",QVariant::fromValue(&connection)},{"controller", QVariant::fromValue(&tasks)},
            {"conversations", QVariant::fromValue(&conversations)}, {"missions", QVariant::fromValue(&missions)},
            {"mcp", QVariant::fromValue(&mcp)}, {"rag", QVariant::fromValue(&rag)},
            {"runtimeConfig", QVariant::fromValue(runtime)},
            {"width", width}, {"height", height}});
    }
    bool load()
    {
        engine.load(QUrl::fromLocalFile(QString(FORGEPILOT_SOURCE_DIR) + "/client/Main.qml"));
        if (engine.rootObjects().isEmpty()) return false;
        window = qobject_cast<QQuickWindow *>(engine.rootObjects().first());
        return window && QTest::qWaitForWindowExposed(window);
    }
    QQuickItem *find(const QString &name, const QString &property = {}, const QString &value = {}, QQuickItem *root = nullptr) const
    {
        if (!root) root = window ? window->contentItem() : nullptr;
        if (!root) return nullptr;
        if (root->objectName() == name && (property.isEmpty() || root->property(property.toUtf8()).toString() == value)) return root;
        for (auto *child : root->childItems()) if (auto *found = find(name, property, value, child)) return found;
        return nullptr;
    }
    // Scroll the real viewports before clicking a delegate, including at minimum width.
    void reveal(QQuickItem *item) const
    {
        for (auto *parent = item ? item->parentItem() : nullptr; parent; parent = parent->parentItem()) {
            if (!parent->property("contentY").isValid() || !parent->property("contentHeight").isValid()) continue;
            const auto top = item->mapToItem(parent, QPointF(0, 0)).y();
            const auto bottom = top + item->height();
            auto offset = parent->property("contentY").toReal();
            if (top < 0) offset += top;
            else if (bottom > parent->height()) offset += bottom - parent->height();
            const auto maximum = qMax<qreal>(0, parent->property("contentHeight").toReal() - parent->height());
            parent->setProperty("contentY", qBound<qreal>(0, offset, maximum));
            QCoreApplication::processEvents();
        }
    }
    bool click(QQuickItem *item) const
    {
        if (!item || !item->isVisible() || !item->isEnabled()) return false;
        // Let newly published sections finish layout before measuring the scroll range.
        window->update(); QTest::qWait(20); reveal(item); window->update(); QTest::qWait(20);
        QTest::mouseClick(window, Qt::LeftButton, Qt::NoModifier,
            item->mapToScene(QPointF(item->width() / 2, item->height() / 2)).toPoint());
        return true;
    }
    bool click(const QString &name) const { return click(find(name)); }
    bool capture(const QString &name) const
    {
        const auto directory = qEnvironmentVariable("FORGEPILOT_UI_OUTPUT");
        if (directory.isEmpty()) return true;
        if (!QDir().mkpath(directory)) return false;
        window->update(); QTest::qWait(60);
        return window->grabWindow().save(directory + '/' + name + ".png");
    }
    bool chooseNode(const QString &id) const
    {
        auto *node = find("workflowNode", "nodeId", id);
        return node && click(node);
    }
    bool expandStage(const QString &id) const
    {
        QPointer<QQuickItem> stage, button;
        // Snapshot commit precedes the QML callLater refresh and delegate layout.
        // Wait for a clickable delegate, then deliver exactly one real click.
        if (!QTest::qWaitFor([&] {
            stage = find("workflowStage", "stageId", id);
            button = find("workflowStageExpand", "stageId", id);
            return stage && (stage->property("expanded").toBool()
                || (button && button->isVisible() && button->isEnabled()
                    && button->width() > 0 && button->height() > 0));
        }, 5000)) return false;
        return stage && (stage->property("expanded").toBool() || click(button));
    }
    QStringList visibleArtifactIds() const
    {
        QStringList ids;
        std::function<void(QQuickItem *)> visit = [&](QQuickItem *item) {
            if (!item) return;
            if (item->objectName() == "workflowArtifactPanel" && item->isVisible()) {
                const auto value = item->property("artifact");
                const auto artifact = value.metaType() == QMetaType::fromType<QJSValue>()
                    ? value.value<QJSValue>().toVariant().toMap() : value.toMap();
                ids.append(artifact.value("artifactId", artifact.value("artifact_id")).toString());
            }
            for (auto *child : item->childItems()) visit(child);
        };
        visit(find("workflowDetails"));
        return ids;
    }
};
}

class WorkflowQmlTests : public QObject {
    Q_OBJECT
private slots:
    void longConversationUpdatesAndPaging_data()
    {
        QTest::addColumn<int>("anchorIndex");
        QTest::newRow("top") << 0;
        QTest::newRow("middle") << 12;
    }
    void longConversationUpdatesAndPaging()
    {
        QFETCH(int, anchorIndex);
        constexpr int pageSize = 50;
        constexpr int latest = 500;
        QString edited;
        int newest = latest;
        Fixture fixture;
        ChatAdmissionFixture chat;
        fixture.intercept = [&](const Request &r) {
            if (!r.path.startsWith("/api/v1/conversations/" + A.toUtf8())) return chat.handle(r);
            const auto before = QUrlQuery(QUrl::fromEncoded(r.path)).queryItemValue("before").toInt();
            const int end = before ? before - 1 : newest;
            const int start = end - pageSize + 1;
            QJsonArray messages;
            for (int id = start; id <= end; ++id) {
                const auto content = QString("Message %1 ").arg(id).repeated(1 + id % 14);
                messages.append(QJsonObject{{"message_id", id}, {"role", id % 2 ? "user" : "assistant"},
                    {"content", id == latest && !edited.isEmpty() ? edited : content}});
            }
            Source::json(r, {{"conversation_id", A}, {"messages", messages}, {"next_before", start > 1 ? start : 0}});
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        auto *model = ui.conversations.messages();
        QTRY_COMPARE(model->count(), pageSize);
        auto *panel = ui.find("conversationView");
        auto *view = ui.find("conversationMessages");
        auto *prompt = ui.find("conversationPrompt");
        QVERIFY(panel && view && prompt);
        prompt->setProperty("text", "unsent draft");
        panel->setProperty("followLatest", false);
        for (int count = 2 * pageSize; count < latest; count += pageSize) {
            ui.conversations.refresh(true);
            QTRY_COMPARE(model->count(), count);
        }
        auto eval = [&](const QString &code) {
            QQmlExpression expression(qmlContext(view), view, code);
            const auto value = expression.evaluate();
            if (expression.hasError()) qWarning() << expression.error();
            return value;
        };
        if (anchorIndex) {
            eval(QString("positionViewAtIndex(%1, ListView.Beginning); contentY += 9; forceLayout()").arg(anchorIndex));
        } else {
            eval("positionViewAtBeginning(); forceLayout()");
        }
        const auto anchorY = eval(QString("itemAtIndex(%1).y - contentY").arg(anchorIndex)).toReal();
        QSignalSpy updates(model, &QAbstractItemModel::dataChanged);
        QSignalSpy inserts(model, &QAbstractItemModel::rowsInserted);
        QSignalSpy resets(model, &QAbstractItemModel::modelReset);
        edited = "edited message";
        ui.conversations.refresh();
        QTRY_COMPARE(model->get(model->count() - 1).value("content").toString(), edited);
        const int editNotifications = updates.count();
        ui.conversations.refresh();
        QTRY_VERIFY(!ui.conversations.loading());
        const int repeatNotifications = updates.count() - editNotifications;
        ui.conversations.refresh(true);
        QTRY_COMPARE(model->count(), latest);
        eval("forceLayout()");
        const auto anchorExpression = QString("itemAtIndex(%1) ? itemAtIndex(%1).y - contentY : undefined")
            .arg(anchorIndex + pageSize);
        QVariant newY;
        const bool anchorRestored = QTest::qWaitFor([&] {
            newY = eval(anchorExpression);
            return newY.isValid() && qAbs(anchorY - newY.toReal()) <= 1;
        }, 1000);
        const int pageInserts = inserts.count();
        ++newest;
        ui.conversations.refresh();
        QTRY_COMPARE(model->count(), newest);
        const int appendChanges = updates.count() - repeatNotifications - editNotifications;
        const int appendInserts = inserts.count() - pageInserts;
        qInfo() << "Changed / repeat dataChanged:" << editNotifications << repeatNotifications
                << "page insert / reset:" << pageInserts << resets.count() << "anchor Y:" << anchorY << newY
                << "append changed / insert:" << appendChanges << appendInserts;
        QCOMPARE(prompt->property("text").toString(), QString("unsent draft"));
        QCOMPARE(editNotifications, 1);
        QCOMPARE(repeatNotifications, 0);
        QCOMPARE(pageInserts, 1);
        QCOMPARE(resets.count(), 0);
        QCOMPARE(inserts.first()[1].toInt(), 0);
        QCOMPARE(inserts.first()[2].toInt(), pageSize - 1);
        QVERIFY(anchorRestored);
        QCOMPARE(appendChanges, 0);
        QCOMPARE(appendInserts, 1);
    }
    void chatSendRecovery_data()
    {
        QTest::addColumn<bool>("existing");
        QTest::addColumn<int>("reply");
        QTest::addColumn<bool>("retry");
        for (bool existing : {false, true}) {
            const QByteArray prefix = existing ? "existing-" : "first-";
            QTest::newRow((prefix + "reject").constData()) << existing << int(ChatAdmissionFixture::Reject) << false;
            QTest::newRow((prefix + "lost-retry").constData()) << existing << int(ChatAdmissionFixture::LoseResponse) << true;
            QTest::newRow((prefix + "lost-reconcile").constData()) << existing << int(ChatAdmissionFixture::LoseResponse) << false;
        }
    }
    void chatSendRecovery()
    {
        QFETCH(bool, existing);
        QFETCH(int, reply);
        QFETCH(bool, retry);
        ChatAdmissionFixture chat;
        chat.hasConversation = existing;
        if (existing) {
            chat.previousMessages = {QJsonObject{{"message_id", 1}, {"role", "user"}, {"content", "之前的问题"}},
                QJsonObject{{"message_id", 2}, {"role", "assistant"}, {"content", "之前的回答"}}};
            chat.messages = chat.previousMessages;
        }
        chat.reply = ChatAdmissionFixture::Reply(reply);
        chat.detailAvailable = false;
        Fixture fixture;
        fixture.intercept = [&](const Request &request) { return chat.handle(request); };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QTRY_COMPARE(ui.conversations.conversationId(), existing ? A : QString{});
        QTRY_VERIFY(!ui.conversations.loading() && !ui.conversations.historyLoading());
        const int previousCount = int(chat.previousMessages.size());
        QCOMPARE(ui.conversations.messages()->count(), previousCount);
        auto *prompt = ui.find("conversationPrompt");
        auto *send = ui.find("sendMessageButton");
        auto *mode = ui.find("chatToolMode");
        auto *repeat = ui.find("retryMessageButton");
        QVERIFY(prompt && send && mode && repeat);
        const QString original = "请保留这条原始提问\n包括换行和末尾空格 ";
        prompt->setProperty("text", original);
        QVERIFY(ui.click(send));
        QTRY_COMPARE(chat.posts.size(), 1);
        QTRY_COMPARE(ui.conversations.conversationId(), A);
        QTRY_VERIFY(!ui.conversations.busy() && !ui.conversations.loading());
        QCOMPARE(chat.creates, existing ? 0 : 1);
        QCOMPARE(chat.posts.first().value("prompt").toString(), original);
        QCOMPARE(prompt->property("text").toString(), original);

        auto expected = original;
        if (reply == ChatAdmissionFixture::Reject) {
            QCOMPARE(chat.accepted.size(), 0);
            QTRY_VERIFY(showsText(ui.window->contentItem(), "问答模型尚未配置。"));
            ui.conversations.refresh();
            QTRY_VERIFY(!ui.conversations.loading());
            QVERIFY(showsText(ui.window->contentItem(), "问答模型尚未配置。"));
            QVERIFY(!ui.conversations.retryPending());
            QVERIFY(send->isEnabled() && mode->isEnabled());
            QVERIFY(!repeat->isVisible());
            prompt->forceActiveFocus();
            QTest::keyClick(ui.window, Qt::Key_End, Qt::ControlModifier);
            QTest::keyClick(ui.window, Qt::Key_X);
            expected += "x";
            QCOMPARE(prompt->property("text").toString(), expected);
            mode->forceActiveFocus();
            QTest::keyClick(ui.window, Qt::Key_Down);
            QCOMPARE(ui.conversations.toolMode(), "fast");
            chat.reply = ChatAdmissionFixture::Accept;
            chat.detailAvailable = true;
            QVERIFY(ui.click(send));
            QTRY_COMPARE(chat.posts.size(), 2);
            QCOMPARE(chat.posts.last().value("tool_mode").toString(), "fast");
        } else {
            QCOMPARE(chat.accepted.size(), 1);
            QVERIFY(ui.conversations.retryPending());
            QVERIFY(!send->isEnabled() && !mode->isEnabled());
            QVERIFY(repeat->isEnabled() && repeat->isVisible());
            chat.reply = ChatAdmissionFixture::Accept;
            if (retry) {
                QVERIFY(ui.click(repeat));
                QTRY_COMPARE(chat.posts.size(), 2);
                QCOMPARE(chat.posts.first(), chat.posts.last());
            } else chat.detailAvailable = true; // Let automatic reconciliation observe the durable result.
        }
        QTRY_COMPARE(ui.conversations.messages()->count(), previousCount + 2);
        QTRY_COMPARE(prompt->property("text").toString(), QString{});
        QVERIFY(!ui.conversations.retryPending());
        QCOMPARE(chat.accepted.size(), 1);
        QVERIFY(!chat.accepted.contains(QString{}));
        QCOMPARE(chat.posts.size(), (retry || reply == ChatAdmissionFixture::Reject) ? 2 : 1);
        QCOMPARE(ui.conversations.messages()->get(previousCount).value("content").toString(), expected);
        QCOMPARE(ui.conversations.messages()->get(previousCount + 1).value("content").toString(), "离线回答");
        QTRY_VERIFY(showsText(ui.window->contentItem(), "离线回答"));
    }
    void lateChatReplyKeepsCurrentDraft_data()
    {
        QTest::addColumn<bool>("switchBackend");
        QTest::newRow("conversation") << false;
        QTest::newRow("backend-with-identical-conversation-id") << true;
    }
    void lateChatReplyKeepsCurrentDraft()
    {
        QFETCH(bool, switchBackend);
        ChatAdmissionFixture chat, otherChat;
        chat.reply = ChatAdmissionFixture::HoldResponse;
        chat.showSecondConversation = !switchBackend;
        Fixture first, second;
        first.intercept = [&](const Request &request) { return chat.handle(request); };
        second.intercept = [&](const Request &request) { return otherChat.handle(request); };
        Ui ui(first);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QTRY_COMPARE(ui.conversations.conversationId(), A);
        QTRY_VERIFY(!ui.conversations.loading());
        auto *prompt = ui.find("conversationPrompt");
        QVERIFY(prompt);
        const QString text = "相同的提问";
        prompt->setProperty("text", text);
        QVERIFY(ui.click("sendMessageButton"));
        QTRY_VERIFY(chat.held.socket);
        if (switchBackend) {
            QVERIFY(ui.connection.setBaseUrl(second.source.url()));
            QTRY_COMPARE(ui.conversations.title(), otherChat.detail(A).value("title").toString());
        } else {
            QVERIFY(ui.click("conversationHistoryEntry_" + B));
            QTRY_COMPARE(ui.conversations.conversationId(), B);
        }
        QTRY_VERIFY(!ui.conversations.loading());
        QCOMPARE(prompt->property("text").toString(), QString{});
        // Equal text makes an unscoped success/clear handler observable on either backend.
        prompt->setProperty("text", text);
        Source::json(chat.held, chat.lastRequest, 202);
        QTRY_VERIFY(!chat.held.socket);
        ui.conversations.refresh();
        QTRY_VERIFY(!ui.conversations.loading());
        QCOMPARE(prompt->property("text").toString(), text);
        QCOMPARE(ui.conversations.messages()->count(), 0);
        QVERIFY(ui.find("sendMessageButton")->isEnabled());
    }
    void initializationAnalysisAndFailureDetails_data()
    {
        QTest::addColumn<int>("initialFiles");
        QTest::newRow("bootstrap") << 0;
        QTest::newRow("starter") << 1;
        QTest::newRow("legacy") << -1;
    }
    void initializationAnalysisAndFailureDetails()
    {
        QFETCH(int, initialFiles);
        Fixture fixture;
        if (initialFiles >= 0) {
            QJsonObject context{{"mode", "bootstrap"}, {"base_commit", QString(40, 'a')}, {"initial_file_count", initialFiles}};
            if (initialFiles) context["initial_file_hashes"] = QJsonObject{{"README.md", QString(64, 'a')}};
            fixture.mission["project_context"] = context;
        } else fixture.mission.remove("project_context");
        const QString summary = "项目结构建议\n来源一：创建 CMake 项目\n来源二：注册加法测试";
        auto items = fixture.artifacts.value("items").toArray();
        for (int i = 0; i < items.size(); ++i) {
            auto artifact = items[i].toObject();
            if (artifact.value("artifact_type") != "EvidenceBundle") continue;
            artifact["content"] = QJsonObject{{"summary", summary}, {"items", QJsonArray{}}};
            items[i] = artifact;
        }
        fixture.artifacts["items"] = items;
        fixture.setPhase("running", "generate_plan");
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId); QTRY_VERIFY(ui.missions.synchronized());
        auto *notice = ui.find("missionInitializationNotice"); QVERIFY(notice);
        QCOMPARE(notice->isVisible(), initialFiles >= 0);
        if (initialFiles > 0) QVERIFY(notice->property("text").toString().contains("1 个起步文件"));
        QVERIFY(ui.expandStage("analysis")); QVERIFY(ui.chooseNode("root_cause_analysis"));
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), summary));
        QVERIFY(showsText(ui.find("workflowDetails"), initialFiles > 0
            ? "当前基线仅含起步文件。以下为项目结构与测试方案分析。" : initialFiles == 0
            ? "当前基线为空，无既有代码证据。以下为项目结构与测试方案分析。"
            : "分析证据为空，请检查分析结果与执行状态。"));
        auto failed = nodeResult({});
        failed["status"] = "failed"; failed["failure_kind"] = "model_contract_violation";
        failed["error_summary"] = "llm_budget";
        failed["decision_summary"] = "模型调用次数已耗尽，分析尚未生成合格结果。";
        failed["metrics"] = QJsonObject{{"duration_ms", 123}, {"model_calls", 4}, {"tool_calls", 2}, {"total_tokens", 30}};
        for (int i = 0; i < fixture.nodes.size(); ++i) {
            auto node = fixture.nodes[i].toObject();
            if (node.value("node_id") != "root_cause_analysis") continue;
            node["status"] = "failed"; node["result"] = failed; fixture.nodes[i] = node;
        }
        fixture.mission["status"] = "failed"; fixture.mission["current_revision"] = 9;
        ui.missions.refresh(); QTRY_COMPARE(ui.missions.revision(), 9); QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(ui.find("workflowNodeError") && ui.find("workflowNodeError")->isVisible());
        const auto error = ui.find("workflowNodeError")->property("value").toString();
        QVERIFY(error.contains("模型调用次数已耗尽")); QVERIFY(error.contains("错误码：llm_budget"));
        QVERIFY(error.contains("模型调用：4")); QVERIFY(error.contains("工具调用：2"));
        QVERIFY(error.contains("耗时：123 ms")); QVERIFY(!error.contains("Token 不足"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void initTestCase()
    {
        // The offscreen Windows platform does not discover the system font folder.
        // Register installed fonts for faithful Chinese screenshot evidence.
        const QDir fonts(QDir(qEnvironmentVariable("WINDIR", "C:/Windows")).filePath("Fonts"));
        for (const auto &name : {"msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguisym.ttf", "seguiemj.ttf"})
            if (QFile::exists(fonts.filePath(name))) QFontDatabase::addApplicationFont(fonts.filePath(name));
        configureClientUi(*qobject_cast<QGuiApplication *>(QCoreApplication::instance()));
    }
    void desktopControlStates_data()
    {
        QTest::addColumn<QString>("name");
        QTest::newRow("new-conversation") << QStringLiteral("newTaskButton");
        QTest::newRow("icon") << QStringLiteral("refreshConversationHistoryButton");
        QTest::newRow("mode") << QStringLiteral("agentWorkbenchModeButton");
        QTest::newRow("history") << QStringLiteral("conversationHistoryEntry_") + MissionId;
    }
    void desktopControlStates()
    {
        QFETCH(QString, name);
        Fixture fixture;
        const QJsonObject existing{{"conversation_id", MissionId}, {"title", "构建日志与测试结果"}, {"messages", QJsonArray{}}};
        auto created = existing;
        created["conversation_id"] = McpId;
        created["title"] = "新对话";
        int createCount = 0;
        fixture.intercept = [&](const Request &request) {
            if (request.path == "/api/v1/conversations" && request.method == "POST") {
                ++createCount;
                Source::json(request, created, 201);
            } else if (request.path.startsWith("/api/v1/conversations?")) {
                const QJsonArray items = createCount ? QJsonArray{created, existing} : QJsonArray{existing};
                Source::json(request, {{"items", items}, {"total", items.size()}});
            } else if (request.path == "/api/v1/conversations/" + MissionId.toUtf8()) {
                Source::json(request, existing);
            } else if (request.path == "/api/v1/conversations/" + McpId.toUtf8()) {
                Source::json(request, created);
            } else return false;
            return true;
        };
        Ui ui(fixture, 1320, 800);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QTRY_COMPARE(ui.conversations.conversationId(), MissionId);
        QTRY_VERIFY(!ui.conversations.loading() && !ui.conversations.historyLoading());
        QTRY_VERIFY(ui.find(name) && ui.find(name)->isVisible());
        auto *button = ui.find(name);
        QTRY_VERIFY(button->width() > 0 && button->isEnabled());
        ui.window->update();
        QTest::qWait(60);
        // The history delegate contains separate actions on its trailing edge.
        const auto inside = button->mapToScene({button->width() / 4, button->height() / 2}).toPoint();
        const QPoint outside(8, 8);
        // Windows re-evaluates hover from the system cursor when a busy button
        // becomes enabled again. QTest's synthetic move alone leaves it behind.
        const bool nativeWindows = QGuiApplication::platformName() == "windows";
        const auto previousCursor = QCursor::pos();
        const auto restoreCursor = qScopeGuard([&] { if (nativeWindows) QCursor::setPos(previousCursor); });
        auto movePointer = [&](QPoint point) {
            if (nativeWindows) QCursor::setPos(ui.window->mapToGlobal(point));
            QTest::mouseMove(ui.window, point);
        };
        auto *surface = button->property("background").value<QQuickItem *>();
        QVERIFY(surface);
        auto fill = [&] { return surface->property("color").value<QColor>(); };
        auto captureButton = [&](const QString &state) {
            const auto dir = qEnvironmentVariable("FORGEPILOT_UI_OUTPUT");
            if (name != "newTaskButton" || dir.isEmpty()) return true;
            if (!QDir().mkpath(dir)) return false;
            ui.window->update();
            QTest::qWait(40);
            const auto frame = ui.window->grabWindow();
            const auto dpr = frame.devicePixelRatio();
            const auto bounds = button->mapRectToScene(button->boundingRect()).adjusted(-4, -4, 4, 4);
            const QRect crop(qRound(bounds.x()*dpr), qRound(bounds.y()*dpr),
                             qRound(bounds.width()*dpr), qRound(bounds.height()*dpr));
            return frame.copy(crop).save(dir + "/new-conversation-" + state + ".png");
        };
        QSignalSpy clicks(button, SIGNAL(clicked()));
        movePointer(outside);
        QTRY_VERIFY(!button->property("hovered").toBool());
        const auto idle = fill();
        QVERIFY(captureButton("default"));
        movePointer(inside);
        QTRY_VERIFY(button->property("hovered").toBool());
        const auto hover = fill();
        QVERIFY(idle != hover);
        QVERIFY(captureButton("hover"));
        QTest::mousePress(ui.window, Qt::LeftButton, Qt::NoModifier, inside);
        QTRY_VERIFY(button->property("down").toBool());
        QVERIFY(fill() != idle && fill() != hover);
        QVERIFY(captureButton("pressed"));
        movePointer(outside);
        QTest::mouseRelease(ui.window, Qt::LeftButton, Qt::NoModifier, outside);
        QCOMPARE(clicks.count(), 0);
        QTRY_COMPARE(fill(), idle);
        movePointer(inside);
        QTest::mousePress(ui.window, Qt::LeftButton, Qt::NoModifier, inside);
        QTest::mouseRelease(ui.window, Qt::LeftButton, Qt::NoModifier, inside);
        QCOMPARE(clicks.count(), 1);
        if (name == "newTaskButton") {
            QTRY_COMPARE(ui.conversations.conversationId(), McpId);
            QCOMPARE(createCount, 1);
        }
        QTRY_VERIFY(button->isEnabled() && !button->property("down").toBool());
        QTRY_VERIFY(button->property("hovered").toBool());
        const auto released = fill();
        movePointer(outside);
        QTRY_VERIFY(!button->property("hovered").toBool());
        QVERIFY(fill() != released);
        if (name == "agentWorkbenchModeButton") QVERIFY(button->property("checked").toBool());
        // Move the focus away with Backtab, then return using the normal tab chain.
        button->forceActiveFocus();
        QTest::keyClick(ui.window, Qt::Key_Backtab);
        QVERIFY(!button->hasActiveFocus());
        QTest::keyClick(ui.window, Qt::Key_Tab);
        QTRY_VERIFY(button->property("visualFocus").toBool());
        if (name == "newTaskButton") {
            for (const QSize size : {QSize(1320, 800), QSize(860, 640)}) {
                ui.window->resize(size);
                QTRY_COMPARE(ui.window->size(), size);
                const auto suffix = size.width() == 860 ? "-minimum" : "-desktop";
                const auto settings = size.width() == 860 ? "compactSettingsButton" : "settingsButton";
                QTRY_VERIFY(ui.find(settings) && ui.find(settings)->isVisible());
                QVERIFY(ui.capture(QStringLiteral("chat") + suffix));
                QVERIFY(ui.click(settings));
                QTRY_VERIFY(ui.find("closeSettingsButton") && ui.find("closeSettingsButton")->isVisible());
                QVERIFY(ui.capture(QStringLiteral("settings") + suffix));
                QVERIFY(ui.click("closeSettingsButton"));
                QTRY_VERIFY(!ui.find("closeSettingsButton") || !ui.find("closeSettingsButton")->isVisible());
            }
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void historyNavigationPreservesTheDraft_data()
    {
        QTest::addColumn<int>("width");
        QTest::addColumn<bool>("docked");
        QTest::newRow("desktop") << 1320 << true;
        QTest::newRow("minimum") << 860 << false;
    }
    void historyNavigationPreservesTheDraft()
    {
        QFETCH(int, width);
        QFETCH(bool, docked);
        Fixture fixture;
        fixture.intercept = [&](const Request &request) {
            if (request.method != "GET" || !request.path.startsWith("/api/v2/missions?")) return false;
            Source::json(request, {{"items", QJsonArray{fixture.mission}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
            return true;
        };
        Ui ui(fixture, width, 640);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QTRY_COMPARE(page->property("historyVisible").toBool(), docked);
        auto *goal = ui.find("missionRequestInput"); QVERIFY(goal && goal->isVisible());
        auto *repository = ui.find("missionRepositoryInput"); QVERIFY(repository && repository->isVisible());
        auto *rag = ui.find("missionUseRag"); QVERIFY(rag && !rag->isVisible());
        auto *graph = ui.find("workflowGraph"); QVERIFY(graph && !graph->isVisible());
        if (docked) {
            auto *sidebar = ui.find("workflowHistorySidebar"); QVERIFY(sidebar && sidebar->isVisible());
            QVERIFY(sidebar->mapToScene(QPointF(sidebar->width(), 0)).x() <= goal->mapToScene(QPointF()).x());
        }
        QVERIFY(ui.capture(docked ? "workflow-compose-wide" : "workflow-compose-narrow"));
        goal->setProperty("text", "保留尚未提交的任务目标");
        repository->setProperty("text", "D:/fixture/draft");
        if (docked) {
            QVERIFY(ui.click("workflowHistoryToggle"));
            QTRY_VERIFY(!page->property("historyVisible").toBool());
        }
        QVERIFY(ui.click("workflowHistoryToggle"));
        QTRY_VERIFY(page->property("historyVisible").toBool());
        QTRY_VERIFY(ui.find("workflowHistorySidebar"));
        auto *sidebar = ui.find("workflowHistorySidebar");
        QTRY_VERIFY(sidebar->isVisible() && sidebar->mapToScene(QPointF()).x() >= -1);
        QTRY_VERIFY(ui.find("missionTaskRow", "taskId", MissionId));
        QVERIFY(ui.click(ui.find("missionTaskRow", "taskId", MissionId)));
        QTRY_COMPARE(ui.missions.taskId(), MissionId);
        QTRY_VERIFY(graph->isVisible());
        QVERIFY(!goal->isVisible());
        QTRY_COMPARE(page->property("historyVisible").toBool(), docked);
        QVERIFY(ui.click("workflowDemandToggle"));
        QTRY_VERIFY(goal->isVisible());
        QVERIFY(!graph->isVisible());
        QCOMPARE(goal->property("text").toString(), QString("保留尚未提交的任务目标"));
        QCOMPARE(repository->property("text").toString(), QString("D:/fixture/draft"));
        if (docked) {
            ui.window->resize(860, 640);
            QTRY_VERIFY(page->property("compactHistory").toBool());
            QTRY_VERIFY(!page->property("historyVisible").toBool());
            QVERIFY(ui.click("workflowHistoryToggle"));
            QTRY_VERIFY(sidebar->isVisible() && sidebar->mapToScene(QPointF()).x() >= -1);
            ui.window->resize(width, 640);
            QTRY_VERIFY(!page->property("compactHistory").toBool());
            QTRY_VERIFY(sidebar->isVisible());
            // An orphaned modal overlay would intercept this click after the drawer redocks.
            QTRY_VERIFY(ui.click(goal) && goal->hasActiveFocus());
            QTest::keyClick(ui.window, Qt::Key_End, Qt::ControlModifier);
            QTest::keyClick(ui.window, Qt::Key_X);
            QCOMPARE(goal->property("text").toString(), QString("保留尚未提交的任务目标x"));
        }
        QVERIFY(fixture.creates.isEmpty());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void openingMissionByIdShowsErrorsInEmptyWorkbench()
    {
        Fixture fixture;
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QVERIFY(ui.click("missionHistoryFiltersToggle"));
        auto *input = ui.find("missionIdInput"); QVERIFY(input && input->isVisible());
        auto *open = ui.find("missionOpenById"); QVERIFY(open);
        QVERIFY(ui.missions.taskId().isEmpty());
        input->setProperty("text", "invalid-id");
        QVERIFY(ui.click(open));
        QCOMPARE(ui.missions.error(), QStringLiteral("任务标识无效。"));
        auto *message = ui.find({}, "text", ui.missions.error());
        QVERIFY(message && message->isVisible());

        input->setProperty("text", MissionId);
        QVERIFY(ui.click(open));
        QTRY_VERIFY(ui.missions.synchronized());
        QCOMPARE(ui.missions.taskId(), MissionId);
        QVERIFY(ui.missions.error().isEmpty());
        QVERIFY(!message->isVisible());
    }
    void productionWorkflowLatencyProfile()
    {
        Fixture fixture;
        QStringList before;
        for (int i = 1; i <= 20000; ++i)
            before.append(QString("    processLine(%1);").arg(i));
        QStringList after = before;
        after[999] = "    processFirstChange();";
        before[1000] = after[1000] = "    // " + QString(180, 'x');
        after[17999] = "    processSecondChange();";
        fixture.reviewDetails = {reviewDetail("src/window.cpp", before.join('\n'), after.join('\n'))};
        fixture.setPhase("running", "reviewer_0");
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QTRY_VERIFY(!page->property("selectedNodeId").toString().isEmpty());
        QVERIFY(ui.expandStage("implementation"));
        QVERIFY(ui.expandStage("verification"));
        QVERIFY(ui.chooseNode("implementer"));
        auto rawClick = [&](QQuickItem *item) {
            if (!item || !item->isVisible() || !item->isEnabled()) return false;
            QTest::mouseClick(ui.window, Qt::LeftButton, Qt::NoModifier,
                item->mapToScene(QPointF(item->width() / 2, item->height() / 2)).toPoint());
            return true;
        };
        auto render = [&] {
            QCoreApplication::processEvents(); ui.window->update();
            return !ui.window->grabWindow().isNull();
        };
        auto measure = [](QElapsedTimer &timer) { return timer.nsecsElapsed() / 1000000.0; };
        QJsonObject results;
        auto record = [&](const QString &name, QList<double> samples) {
            std::sort(samples.begin(), samples.end());
            const auto median = (samples[(samples.size() - 1) / 2] + samples[samples.size() / 2]) / 2;
            const auto p95 = samples[(95 * samples.size() + 99) / 100 - 1];
            results[name] = QJsonObject{{"samples", samples.size()}, {"p50_ms", median}, {"p95_ms", p95}};
            qInfo().noquote() << "workflow_profile" << name << "p50_ms=" << median << "p95_ms=" << p95;
        };
        QList<double> modes, nodes, pages, refreshes, updates;
        QElapsedTimer timer;
        for (int i = 0; i < 20; ++i) {
            timer.start(); QVERIFY(rawClick(ui.find(i % 2 ? "agentWorkbenchModeButton" : "freeChatModeButton")));
            QCOMPARE(page->isVisible(), bool(i % 2)); QVERIFY(render()); modes.append(measure(timer));
        }
        for (int i = 0; i < 20; ++i) {
            const QString node = i % 2 ? "implementer" : "reviewer_0";
            auto *button = ui.find("workflowNode", "nodeId", node); QVERIFY(button); ui.reveal(button);
            timer.start(); QVERIFY(rawClick(button));
            QCOMPARE(page->property("selectedNodeId").toString(), node); QVERIFY(render()); nodes.append(measure(timer));
        }
        QVERIFY(ui.click("workflowNodeOpenChanges"));
        QQuickItem *rows = nullptr;
        QTRY_VERIFY((rows = ui.find("changeReaderRows")) && rows->property("count").toInt() == 20000);
        ui.window->resize(860, 640);
        QVERIFY(render());
        auto visibleLine = [&](const QString &code) {
            auto *cell = ui.find("changeReaderNewCell", "code", code);
            if (!cell || !cell->isVisible()) return false;
            const qreal top = cell->mapToItem(rows, QPointF()).y();
            return top >= -1 && top + cell->height() <= rows->height() + 1;
        };
        QTRY_VERIFY(visibleLine("    processFirstChange();"));
        QVERIFY(visibleLine(before[998]));
        QVERIFY(ui.capture("workflow-code-changes-narrow"));
        const auto readingWidth = rows->width();
        QVERIFY(ui.click("changeReaderToggleFiles"));
        auto *file = ui.find("changeReaderFile", "path", "src/window.cpp");
        QVERIFY(file && file->isVisible());
        QCOMPARE(rows->width(), readingWidth);
        QVERIFY(ui.click("changeReaderToggleFiles"));
        QVERIFY(visibleLine("    processFirstChange();"));
        auto *bar = ui.find("changeReaderNewHorizontal");
        QVERIFY(bar && bar->isVisible());
        QVERIFY(bar->property("size").toReal() < 0.8);
        QVERIFY(bar->setProperty("position", 0.2));
        auto *longLine = ui.find("changeReaderNewCell", "code", after[1000]);
        QVERIFY(longLine && longLine->property("offset").toReal() > 0);
        for (int i = 0; i < 20; ++i) {
            auto *jump = ui.find(i % 2 ? "changeReaderPrevious" : "changeReaderNext");
            QVERIFY(jump);
            timer.start(); QVERIFY(rawClick(jump));
            QVERIFY(render()); pages.append(measure(timer));
            const QString expected = i % 2 ? "    processFirstChange();" : "    processSecondChange();";
            QTRY_VERIFY(visibleLine(expected));
            QCOMPARE(bar->property("offset").toReal(), 0.0);
        }
        // A 20,000-line comparison creates delegates only around the viewport.
        auto *content = qobject_cast<QQuickItem *>(rows->property("contentItem").value<QObject *>());
        QVERIFY(content);
        QVERIFY(content->childItems().size() < 300);
        QVERIFY(rows->setProperty("contentY", 0));
        QTRY_VERIFY(visibleLine(before.first()));
        QVERIFY(rows->setProperty("contentY", rows->property("contentHeight").toReal() - rows->height()));
        QTRY_VERIFY(visibleLine(before.last()));
        const auto retainedOffset = rows->property("contentY").toReal();
        QVERIFY(bar->setProperty("position", 0.2));
        const auto horizontalOffset = bar->property("offset").toReal();
        QVERIFY(horizontalOffset > 0);
        QPointer<QQuickItem> retainedRows(rows);
        auto otherMission = fixture.mission;
        otherMission["task_id"] = B;
        otherMission["last_event_id"] = B + ":8";
        fixture.intercept = [&](const Request &request) {
            if (!request.path.startsWith("/api/v2/missions?")) return false;
            Source::json(request, {{"items", QJsonArray{otherMission, fixture.mission}}, {"total", 2},
                {"next_cursor", QJsonValue::Null}});
            return true;
        };
        ui.missions.refreshMissions();
        QTRY_COMPARE(ui.missions.missions()->count(), 2);
        QCOMPARE(ui.missions.taskId(), MissionId);
        QCOMPARE(ui.find("changeReaderRows"), retainedRows.data());
        QCOMPARE(rows->property("contentY").toReal(), retainedOffset);
        QCOMPARE(bar->property("offset").toReal(), horizontalOffset);
        for (int i = 0; i < 20; ++i) {
            timer.start(); QVERIFY(QMetaObject::invokeMethod(page, "refreshView"));
            refreshes.append(measure(timer));
        }
        for (int i = 0; i < 12; ++i) {
            const auto revision = 9 + i;
            fixture.setPhase("running", i % 2 ? "validation_1" : "repair_1", revision);
            QTRY_VERIFY(!fixture.streams.isEmpty() && fixture.streams.last().socket);
            const auto requestStart = fixture.source.requests.size();
            timer.start(); fixture.sendEvent("node.completed", "reviewer_0");
            QVERIFY(QTest::qWaitFor([&] { return ui.missions.revision() == revision && ui.missions.synchronized(); }, 10000));
            QVERIFY(render()); updates.append(measure(timer));
            // Each update reads the graph and artifacts between the two Mission reads.
            int detailReads = 0;
            for (int r = requestStart; r < fixture.source.requests.size(); ++r)
                if (fixture.source.requests[r].method == "GET"
                        && fixture.source.requests[r].path.startsWith("/api/v2/missions/")
                        && !fixture.source.requests[r].path.contains("/changes?")) ++detailReads;
            QCOMPARE(detailReads, 4);
            const auto records = page->property("nodeRecords").value<QJSValue>().toVariant().toList();
            bool activeVisible = false;
            for (const auto &record : records) {
                const auto node = record.toMap();
                if (node.value("nodeId") == (i % 2 ? "validation_1" : "repair_1")
                        && node.value("status") == "running") activeVisible = true;
            }
            QVERIFY(activeVisible);
            QVERIFY(retainedRows); QCOMPARE(ui.find("changeReaderRows"), retainedRows.data());
            QCOMPARE(rows->property("contentY").toReal(), retainedOffset);
            QCOMPARE(bar->property("offset").toReal(), horizontalOffset);
            QCOMPARE(page->property("selectedNodeId").toString(), QString("implementer"));
        }
        record("mode_switch_to_frame", modes); record("node_selection_to_frame", nodes);
        record("long_diff_page_to_frame", pages); record("unchanged_view_refresh_cpu", refreshes);
        record("sse_to_view_frame", updates);
        results["scope"] = "Real Main.qml / production WorkflowPage, loopback HTTP/SSE fixture, offscreen software renderer; frame readback included except refresh CPU";
        results["file_lines"] = before.size();
        const auto outputPath = qEnvironmentVariable("FORGEPILOT_WORKFLOW_PROFILE");
        if (!outputPath.isEmpty()) {
            QVERIFY2(!QFileInfo::exists(outputPath), "Profile output already exists; choose a new evidence path");
            QSaveFile output(outputPath); QVERIFY(output.open(QIODevice::WriteOnly));
            output.write(QJsonDocument(results).toJson()); QVERIFY(output.commit());
        }
        QVERIFY(bar->setProperty("position", 0));
        QVERIFY(ui.capture("stage5-main-workflow-long-diff"));

        // The periodic file list read can also fail during a stream outage.
        // Reconnecting with another file must not move this unchanged comparison.
        QVERIFY(ui.click("changeReaderCurrentTask"));
        QTRY_VERIFY(visibleLine("    processFirstChange();"));
        QVERIFY(ui.click("changeReaderNext"));
        QTRY_VERIFY(visibleLine("    processSecondChange();"));
        QVERIFY(bar->setProperty("position", 0.2));
        const auto secondOffset = rows->property("contentY").toReal();
        auto *review = ui.missions.changeReview();
        fixture.intercept = [](const Request &request) {
            if (!request.path.contains("/changes?")) return false;
            Source::json(request, {{"error", QJsonObject{{"code", "unavailable"}, {"message", "Offline"},
                {"task_id", MissionId}, {"details", QJsonArray{}}}}}, 503);
            return true;
        };
        QTRY_COMPARE(review->candidateStatus(), QString("unavailable"));
        QTRY_VERIFY(showsText(ui.find("workflowCodeChangeReader"), "当前显示上次读取的版本"));
        QVERIFY(!review->canKeep() && !review->canUndo() && !review->canRevise());
        fixture.streams.last().socket->disconnectFromHost();
        QTRY_COMPARE(ui.missions.connectionState(), "recovering");
        fixture.intercept = {};
        fixture.reviewVersion = QString(64, 'f');
        fixture.reviewDetails.prepend(reviewDetail("src/another.cpp", {}, "created offline"));
        fixture.setPhase("running", "repair_1", 21);
        QTRY_COMPARE(ui.missions.revision(), 21);
        QTRY_COMPARE(review->taskChangeCount(), 2);
        QVERIFY(review->error().isEmpty());
        QTRY_VERIFY(visibleLine("    processSecondChange();"));
        QCOMPARE(rows->property("contentY").toReal(), secondOffset);
        QCOMPARE(bar->property("offset").toReal(), horizontalOffset);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void ragSettingsUseVisibleRepository()
    {
        QTemporaryDir chat, task;
        QVERIFY(chat.isValid() && task.isValid());
        Fixture fixture;
        fixture.mission["repository_path"] = task.path();
        QStringList operations, targets;
        fixture.intercept = [&](const Request &request) {
            if (request.path == "/api/v1/conversations/" + A.toUtf8()) {
                Source::json(request, {{"conversation_id", A}, {"title", "聊天 A"},
                    {"repository_path", chat.path()}, {"messages", QJsonArray{}}});
                return true;
            }
            if (!request.path.startsWith("/api/v1/rag/")) return false;
            const QUrl url = QUrl::fromEncoded(request.path);
            if (url.path().endsWith("/events")) {
                Source::stream(request, ": ready\n\n", false);
                return true;
            }
            const QString operation = request.method + ' ' + url.path().section('/', -1);
            operations.append(operation);
            targets.append(request.method == "POST" ? request.body.value("repository_path").toString()
                : QUrlQuery(url).queryItemValue("repository_path", QUrl::FullyDecoded));
            const bool running = operation == "POST index";
            const bool deleted = operation == "DELETE index";
            Source::json(request, {{"repository_id", QString(64, 'a')}, {"enabled", true}, {"available", true},
                {"status", running ? "indexing" : deleted ? "empty" : "ready"}, {"running", running},
                {"revision", operations.size()}, {"operation_id", running ? QJsonValue(QString(32, 'c')) : QJsonValue::Null},
                {"total_files", 1}, {"processed", 0}, {"chunks", 0}, {"file_count", deleted ? 0 : 1},
                {"dirty_file_count", 0}, {"failed_file_count", 0}, {"last_indexed_at", QJsonValue::Null},
                {"error_code", QJsonValue::Null}});
            return true;
        };
        Ui ui(fixture);
        ui.rag.setBaseUrl(fixture.source.url());
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        auto exerciseIndex = [&](const QString &settingsButton, const QString &expected) {
            operations.clear(); targets.clear();
            QVERIFY(ui.click(settingsButton));
            QTRY_COMPARE(ui.rag.status(), QString("ready"));
            QVERIFY(ui.find("codeIndexTarget")->property("text").toString().contains(expected));
            QVERIFY(ui.click("buildCodeIndexButton"));
            QTRY_VERIFY(ui.rag.running());
            QVERIFY(ui.click("cancelCodeIndexButton"));
            QTRY_VERIFY(!ui.rag.running());
            QVERIFY(ui.click("deleteCodeIndexButton"));
            QVERIFY(ui.click("confirmDeleteCodeIndexButton"));
            QTRY_COMPARE(ui.rag.status(), QString("empty"));
            QCOMPARE(operations, QStringList({"GET status", "POST index", "POST cancel", "DELETE index"}));
            QCOMPARE(targets, QStringList(4, expected));
            QVERIFY(ui.click("closeSettingsButton"));
        };
        ui.conversations.selectConversation(A);
        QTRY_COMPARE(ui.conversations.repositoryPath(), chat.path());
        exerciseIndex("settingsButton", chat.path());
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QVERIFY(ui.click("workbenchSettingsButton"));
        QTRY_VERIFY(ui.rag.repositoryPath().isEmpty());
        QVERIFY(ui.find("codeIndexTarget")->property("text").toString().contains("待选择"));
        QVERIFY(!ui.find("buildCodeIndexButton")->isEnabled());
        QVERIFY(!ui.find("deleteCodeIndexButton")->isEnabled());
        QVERIFY(ui.click("closeSettingsButton"));
        auto *input = ui.find("missionRepositoryInput"); QVERIFY(input);
        input->setProperty("text", task.path().left(3));
        input->setProperty("text", task.path());
        QVERIFY(ui.rag.repositoryPath().isEmpty());
        exerciseIndex("workbenchSettingsButton", task.path());
        input->setProperty("text", chat.path());
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        exerciseIndex("workbenchSettingsButton", task.path());
        QVERIFY(ui.click("workflowDemandToggle"));
        exerciseIndex("workbenchSettingsButton", chat.path());
        auto *dialog = ui.window->findChild<QObject *>("settingsDialog"); QVERIFY(dialog);
        QTRY_VERIFY(!dialog->property("visible").toBool());
        const auto beforeIdle = operations.count("GET status");
        QTest::qWait(11000);  // Two full production polling intervals.
        const auto idleReads = operations.count("GET status") - beforeIdle;
        QElapsedTimer reopen; reopen.start();
        QVERIFY(ui.click("workbenchSettingsButton"));
        QTRY_COMPARE_WITH_TIMEOUT(operations.count("GET status"), beforeIdle + idleReads + 1, 1500);
        qInfo() << "RAG closed idle GETs in 11s:" << idleReads
                << "reopen to loopback GET observed (ms):" << reopen.elapsed();
        QCOMPARE(idleReads, 0);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void runtimeConfigurationFirstRunAndSettingsShareFormWithoutBackend()
    {
        QTemporaryDir directory; QVERIFY(directory.isValid());
        const auto path = directory.filePath("config.json");
        RuntimeConfigController runtime;
        runtime.setHelperCommand(QCoreApplication::applicationFilePath(), {"--runtime-config-fixture"}, path);
        Fixture fixture; Ui ui(fixture, 1280, 900, &runtime);
        ui.tasks.setBaseUrl(QUrl("http://127.0.0.1:1")); ui.missions.setBaseUrl(QUrl("http://127.0.0.1:1"));
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QTRY_VERIFY(runtime.loaded()); QVERIFY(runtime.wizardRequired());
        auto *dialog = ui.window->findChild<QObject *>("runtimeConfigDialog"); QVERIFY(dialog);
        QTRY_VERIFY(dialog->property("visible").toBool());
        auto *key = ui.find("runtimeApiKey"); QVERIFY(key);
        key->setProperty("text", "private-pipe-key");
        QVERIFY(ui.click("runtimeConfigSave"));
        QTRY_VERIFY(!runtime.busy()); QVERIFY(runtime.configured()); QVERIFY(!runtime.wizardRequired());
        QCOMPARE(key->property("text").toString(), QString{});
        QVERIFY(ui.find("runtimeConfigEffectiveTime")->property("text").toString().contains("重启"));
        QVERIFY(ui.capture("runtime-configuration-saved"));
        QFile saved(path); QVERIFY(saved.open(QIODevice::ReadOnly)); const auto original = saved.readAll(); saved.close();
        QVERIFY(!original.contains("private-pipe-key"));
        QVERIFY(ui.click("runtimeConfigClose")); QTRY_VERIFY(!dialog->property("visible").toBool());
        QVERIFY(ui.click("settingsButton")); QVERIFY(ui.click("openRuntimeConfigButton"));
        QTRY_VERIFY(dialog->property("visible").toBool());
        QCOMPARE(ui.window->findChild<QObject *>("runtimeConfigDialog"), dialog);
        auto *task = ui.find("runtimeTaskModel"); QVERIFY(task); task->setProperty("text", "reject");
        QVERIFY(QMetaObject::invokeMethod(task, "textEdited")); key->setProperty("text", "private-pipe-key");
        QVERIFY(ui.click("runtimeConfigSave")); QTRY_VERIFY(!runtime.busy());
        QVERIFY(runtime.configured()); QVERIFY(!runtime.errors().isEmpty());
        QCOMPARE(runtime.fields().value("task_model").toString(), "fixture-task");
        QCOMPARE(key->property("text").toString(), QString{});
        QVERIFY(saved.open(QIODevice::ReadOnly)); QCOMPARE(saved.readAll(), original);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void runtimeConfigurationRealPythonHelperSavesDpapiAndMissionInputs()
    {
        QTemporaryDir directory; QVERIFY(directory.isValid());
        const auto root = QString(FORGEPILOT_SOURCE_DIR);
        const auto python = qEnvironmentVariable("FORGEPILOT_TEST_PYTHON", root + "/agent.venv/Scripts/python.exe");
        QVERIFY2(QFileInfo::exists(python), "Set FORGEPILOT_TEST_PYTHON to the existing Python 3.12 environment");
        const auto configPath = directory.filePath("config.json");
        const QStringList launcher{"-X", "utf8", "-I", root + "/agent/desktop.py"};
        RuntimeConfigController runtime;
        runtime.setHelperCommand(python, launcher, configPath);
        Fixture fixture; Ui ui(fixture, 1280, 900, &runtime);
        ui.tasks.setBaseUrl(QUrl("http://127.0.0.1:1")); ui.missions.setBaseUrl(QUrl("http://127.0.0.1:1"));
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QTRY_VERIFY_WITH_TIMEOUT(runtime.loaded() && !runtime.busy(), 15000);
        auto *dialog = ui.window->findChild<QObject *>("runtimeConfigDialog"); QVERIFY(dialog);
        QTRY_VERIFY(dialog->property("visible").toBool()); QVERIFY(!runtime.configured());
        const QList<QPair<QString, QString>> values{{"runtimeBaseUrl", "http://127.0.0.1:1/v1"},
            {"runtimeChatModel", "offline-chat"}, {"runtimeTaskModel", "offline-task"},
            {"runtimeReviewModel", "offline-review"}, {"runtimeSummaryModel", "offline-summary"},
            {"runtimeTaskFamily", "writer"}, {"runtimeReviewFamily", "reviewer"}};
        for (const auto &[name, value] : values) {
            auto *input = ui.find(name); QVERIFY2(input, qPrintable(name)); input->setProperty("text", value);
            QVERIFY(QMetaObject::invokeMethod(input, "textEdited"));
        }
        QTcpServer occupied;
        QVERIFY(occupied.listen(QHostAddress::LocalHost));
        auto *port = ui.find("runtimePort"); QVERIFY(port);
        port->setProperty("value", occupied.serverPort());
        QVERIFY(QMetaObject::invokeMethod(port, "valueModified"));
        auto *key = ui.find("runtimeApiKey"); QVERIFY(key);
        const QString dummyKey = "offline-gui-dummy-key-not-a-real-credential";
        key->setProperty("text", dummyKey); QVERIFY(ui.click("runtimeConfigSave"));
        QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QVERIFY2(runtime.configured(), qPrintable(runtime.message()));
        QVERIFY(runtime.hasApiKey()); QVERIFY(runtime.errors().isEmpty()); QVERIFY(!runtime.warnings().isEmpty());
        QCOMPARE(key->property("text").toString(), QString{});
        QFile config(configPath); QVERIFY(config.open(QIODevice::ReadOnly));
        const auto bytes = config.readAll(); config.close(); QVERIFY(!bytes.contains(dummyKey.toUtf8()));
        const auto saved = QJsonDocument::fromJson(bytes).object();
        QCOMPARE(saved.value("chat_model").toString(), "offline-chat");
        QCOMPARE(saved.value("task_model").toString(), "offline-task");
        QCOMPARE(saved.value("review_model").toString(), "offline-review");
        QCOMPARE(saved.value("summary_model").toString(), "offline-summary");
        QCOMPARE(saved.value("task_model_family").toString(), "writer");
        QCOMPARE(saved.value("review_model_family").toString(), "reviewer");
        QFile encrypted(directory.filePath(saved.value("credential_file").toString())); QVERIFY(encrypted.open(QIODevice::ReadOnly));
        const auto protectedKey = encrypted.readAll(); QVERIFY(!protectedKey.isEmpty()); QVERIFY(!protectedKey.contains(dummyKey.toUtf8()));
        QVERIFY(runtime.restartRequired());
        QProcess routes;
        const auto inspect = QString::fromUtf8(R"PY(
import asyncio, json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / 'agent'))
from forgepilot.desktop_configuration import read_config, load_saved_key
from forgepilot.settings import model_gateway_from_args
from forgepilot.server import parser
config = Path(sys.argv[2])
data = read_config(config)
os.environ['FORGEPILOT_API_KEY'] = load_saved_key(config)
args = parser().parse_args(data['server_args'])
for name in ('base_url', 'chat_model', 'task_model', 'review_model', 'summary_model',
             'task_model_family', 'review_model_family'):
    setattr(args, name, data[name])
gateway = model_gateway_from_args(args)
names = ('chat', 'task', 'orchestration', 'analysis', 'implementation', 'repair', 'review', 'summary')
result = {name: {'model': gateway.router.resolve(name).primary.model,
                 'family': gateway.router.resolve(name).primary.family} for name in names}
assert not gateway._providers
asyncio.run(gateway.aclose())
print(json.dumps(result))
)PY");
        routes.start(python, {"-X", "utf8", "-I", "-c", inspect, root, configPath});
        QTRY_VERIFY_WITH_TIMEOUT(routes.state() == QProcess::NotRunning, 10000);
        QCOMPARE(routes.exitCode(), 0);
        const auto routing = QJsonDocument::fromJson(routes.readAllStandardOutput()).object();
        for (const auto &role : {"task", "orchestration", "analysis", "implementation", "repair"})
            QCOMPARE(routing.value(role).toObject().value("model").toString(), "offline-task");
        QCOMPARE(routing.value("review").toObject().value("model").toString(), "offline-review");
        QVERIFY(routing.value("review").toObject().value("family") != routing.value("implementation").toObject().value("family"));
        QCOMPARE(routing.value("chat").toObject().value("model").toString(), "offline-chat");
        QCOMPARE(routing.value("summary").toObject().value("model").toString(), "offline-summary");
        QVERIFY(ui.capture("runtime-configuration-real-helper"));
        {
            const auto stop = qScopeGuard([&] {
                QCOMPARE(QProcess::execute(python, launcher + QStringList{"stop", "--config", configPath}), 0);
            });
            QSignalSpy accepted(&runtime, &RuntimeConfigController::restartAccepted);
            QVERIFY(ui.click("runtimeConfigRestart"));
            QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 30000);
            QCOMPARE(accepted.count(), 0);
            QVERIFY(dialog->property("visible").toBool());
            QVERIFY(runtime.configured() && runtime.restartAllowed() && runtime.restartRequired());
            auto *notice = ui.find("runtimeConfigMessage"); QVERIFY(notice && notice->isVisible());
            QVERIFY2(notice->property("text").toString().contains("端口"), qPrintable(runtime.message()));
            QVERIFY(config.open(QIODevice::ReadOnly)); QCOMPARE(config.readAll(), bytes); config.close();

            occupied.close();
            QVERIFY(ui.click("runtimeConfigRestart"));
            QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 180000);
            QCOMPARE(accepted.count(), 1);
            QVERIFY(!runtime.restartRequired());
        }
        // A Python-generated configuration is reloaded through the same helper,
        // without checking model endpoints.
        QVERIFY(ui.click("runtimeConfigReload")); QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QVERIFY(runtime.configured()); QVERIFY(runtime.hasApiKey());
        QCOMPARE(runtime.fields().value("task_model").toString(), "offline-task");
        auto *modelPath = ui.find("runtimeExternalModelConfig"); QVERIFY(modelPath);
        QVERIFY(!modelPath->isVisible());
        QVERIFY(ui.find("runtimeReviewModel")->isVisible());

        // Point the same launcher at a manually managed file, then reload the dialog.
        const auto manualPath = directory.filePath("manual routes.json");
        auto args = saved.value("server_args").toArray();
        const auto modelFlag = args.toVariantList().indexOf(QStringLiteral("--model-config"));
        QVERIFY(modelFlag >= 0);
        Source general, reviewer;
        general.handle = [](const Request &request) {
            if (request.body.value("stream").toBool()) {
                Source::stream(request, "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"OK\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n");
                return;
            }
            const QJsonObject reply{{"message", QJsonObject{{"role", "assistant"}, {"content", "OK"}}},
                                    {"finish_reason", "stop"}};
            Source::json(request, {{"choices", QJsonArray{reply}}});
        };
        reviewer.handle = [](const Request &request) { Source::json(request, {}, 403); };
        QFile generated(args.at(modelFlag + 1).toString()); QVERIFY(generated.open(QIODevice::ReadOnly));
        auto models = QJsonDocument::fromJson(generated.readAll()).object();
        auto profiles = models.value("profiles").toArray();
        for (auto it = profiles.begin(); it != profiles.end(); ++it) {
            auto profile = (*it).toObject();
            const auto endpoint = profile.value("profile_id") == "desktop-review" ? reviewer.url() : general.url();
            profile["base_url"] = endpoint.toString() + "/v1";
            profile["model"] = "same-name";
            *it = profile;
        }
        models["profiles"] = profiles;
        QFile manual(manualPath); QVERIFY(manual.open(QIODevice::WriteOnly));
        manual.write(QJsonDocument(models).toJson()); manual.close();
        args[modelFlag + 1] = manualPath;
        auto external = saved;
        external["server_args"] = args;
        QVERIFY(config.open(QIODevice::WriteOnly | QIODevice::Truncate));
        config.write(QJsonDocument(external).toJson()); config.close();
        QVERIFY(ui.click("runtimeConfigReload")); QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QVERIFY(modelPath->isVisible());
        QVERIFY(QDir::fromNativeSeparators(modelPath->property("text").toString()).contains(manualPath));
        QVERIFY(!ui.find("runtimeBaseUrl")->isVisible());
        QVERIFY(!ui.find("runtimeReviewModel")->isVisible());
        QVERIFY(ui.click("runtimeCloudAllowed")); QVERIFY(ui.click("runtimeConfigSave"));
        QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QVERIFY2(runtime.errors().isEmpty(), qPrintable(runtime.message()));
        QVERIFY(config.open(QIODevice::ReadOnly));
        const auto updatedArgs = QJsonDocument::fromJson(config.readAll()).object().value("server_args").toArray();
        QVERIFY(updatedArgs.contains("--mission-allow-cloud-model"));
        QVERIFY(updatedArgs.contains(manualPath));
        QVERIFY(general.requests.isEmpty()); QVERIFY(reviewer.requests.isEmpty());
        QVERIFY(ui.click("runtimeConfigCheck")); QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QCOMPARE(general.requests.size(), 1); QCOMPARE(reviewer.requests.size(), 1);
        QCOMPARE(general.requests.first().body.value("model").toString(), "same-name");
        QCOMPARE(reviewer.requests.first().body.value("model").toString(), "same-name");
        QCOMPARE(runtime.errors().size(), 1);
        const auto error = runtime.errors().first().toMap();
        QCOMPARE(error.value("purpose").toString(), "review");
        auto *errorLabel = ui.find("runtimeCheck_text_review");
        QVERIFY(errorLabel && errorLabel->isVisible());
        QVERIFY(errorLabel->property("text").toString().contains(error.value("message").toString()));
        QVERIFY(ui.click("runtimeStreamCheck")); QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QVERIFY(ui.click("runtimeToolsCheck")); QTRY_VERIFY_WITH_TIMEOUT(!runtime.busy(), 15000);
        QCOMPARE(general.requests.size(), 3); QCOMPARE(reviewer.requests.size(), 3);
        for (const auto &capability : {"text", "stream", "tools"}) {
            auto *label = ui.find("runtimeCheck_" + QString(capability) + "_chat");
            QVERIFY(label && label->isVisible());
            const auto text = label->property("text").toString();
            QVERIFY2(text.contains("主模型 same-name"), qPrintable(text));
            QVERIFY2(text.contains(QString(capability) == "tools" ? "失败" : "通过"), qPrintable(text));
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void mcpEditorOffersScopesSupportedByTransport()
    {
        Fixture fixture;
        fixture.intercept = [](const Request &request) {
            if (request.path != "/api/v1/mcp/servers/" + McpId.toUtf8()) return false;
            Source::json(request, {{"name", "旧本地服务"}, {"transport", "stdio"}, {"revision", 1},
                {"connection", QJsonObject{{"command", QCoreApplication::applicationFilePath()}}},
                {"modes", QJsonArray{"chat"}}, {"catalog_hash", "test-catalog"}, {"enabled", true},
                {"selected_tools", QJsonArray{"lookup"}}});
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("settingsButton"));
        QTRY_VERIFY(ui.mcp.statusKnown() && !ui.mcp.loading());
        ui.mcp.edit();
        auto *chat = ui.find("mcpChatScope"); QVERIFY(chat);
        auto *work = ui.find("mcpTaskScope"); QVERIFY(work);
        QTRY_VERIFY(chat->isVisible() && work->isVisible());
        QVERIFY(chat->property("checked").toBool() && work->property("checked").toBool());
        ui.mcp.setKind(2);
        QVERIFY(!chat->isVisible() && work->isVisible());
        QCOMPARE(ui.mcp.draft().value("modes").toList(), QVariantList{"task"});

        ui.mcp.closeEditor();
        ui.mcp.edit(McpId);
        QTRY_VERIFY(ui.mcp.existing());
        QVERIFY(!chat->isVisible() && work->isVisible());
        QVERIFY(!work->property("checked").toBool());
        QVERIFY(!ui.mcp.canSave());
        QVERIFY(ui.click(work));
        QCOMPARE(ui.mcp.draft().value("modes").toList(), QVariantList{"task"});
        QVERIFY(ui.mcp.canSave());
    }
    void terminalSkillDraftFromHistory_data()
    {
        QTest::addColumn<QString>("status");
        QTest::newRow("success") << QString("succeeded");
        QTest::newRow("failure") << QString("failed");
        QTest::newRow("cancelled") << QString("cancelled");
    }
    void terminalSkillDraftFromHistory()
    {
        QFETCH(QString, status);
        Fixture fixture;
        fixture.setPhase(status, "");
        const auto examples = fixtureJson("protocol/examples.json");
        auto draft = examples.value("skill_draft_create_response").toObject();
        draft["source_mission_id"] = MissionId;
        const QString note = "Check the row value before inspecting view notifications.";
        QJsonObject create, patch;
        bool sourceFilter = false;
        fixture.intercept = [&](const Request &request) {
            if (request.path.startsWith("/api/v2/missions?")) {
                Source::json(request, {{"items", QJsonArray{fixture.mission}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
            } else if (request.path.startsWith("/api/v2/skill-drafts?")) {
                sourceFilter = QUrlQuery(QUrl::fromEncoded(request.path)).queryItemValue("source_mission_id") == MissionId;
                Source::json(request, {{"drafts", QJsonArray{}}, {"next_offset", QJsonValue::Null}});
            } else if (request.path == "/api/v2/missions/" + MissionId.toUtf8() + "/skill-drafts") {
                create = request.body;
                auto data = draft.value("data").toObject();
                data["developer_note"] = create.value("developer_note");
                draft["data"] = data;
                Source::json(request, draft, 201);
            } else if (request.path == "/api/v2/skill-drafts/" + draft["draft_id"].toString().toUtf8()) {
                if (request.method == "PATCH") {
                    patch = request.body;
                    Source::json(request, examples.value("skill_save_conflict_error").toObject(), 409);
                } else Source::json(request, draft);
            } else return false;
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QTRY_VERIFY(ui.find("missionTaskRow", "taskId", MissionId));
        QVERIFY(ui.click(ui.find("missionTaskRow", "taskId", MissionId)));
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowExtractSkillButton"));
        QTRY_VERIFY(sourceFilter);
        QTRY_VERIFY(ui.find("skillDraftNote") && ui.find("skillDraftNote")->isVisible());
        ui.find("skillDraftNote")->setProperty("text", note);
        QVERIFY(ui.click("skillDraftCreateManual"));
        QTRY_COMPARE(create.value("developer_note").toString(), note);
        QCOMPARE(create.value("generation_mode").toString(), QString("manual"));
        const QString edited = "Inspect the model row";
        QTRY_VERIFY(ui.find("skillDraftName") && ui.find("skillDraftName")->isVisible());
        ui.find("skillDraftName")->setProperty("text", edited);
        QVERIFY(ui.click("skillDraftSave"));
        QTRY_COMPARE(patch.value("name").toString(), edited);
        QCOMPARE(patch.value("expected_revision").toInt(), 1);
        QTRY_VERIFY(ui.find("skillDraftError") && ui.find("skillDraftError")->isVisible());
        QVERIFY(ui.find("skillDraftError")->property("text").toString().contains("冲突"));
        QCOMPARE(ui.find("skillDraftName")->property("text").toString(), edited);
        QVERIFY(ui.missions.error().isEmpty());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void retrySkillGenerationKeepsDeveloperEdit()
    {
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        const auto examples = fixtureJson("protocol/examples.json");
        auto draft = examples.value("skill_generate_accepted_response").toObject();
        draft["source_mission_id"] = MissionId;
        const auto path = "/api/v2/skill-drafts/" + draft.value("draft_id").toString().toUtf8();
        const auto completed = [&](const QString &example) {
            auto result = draft;
            auto attempt = examples.value(example).toObject();
            auto data = draft.value("data").toObject();
            data["generation_status"] = attempt.value("status");
            result["data"] = data;
            result["latest_attempt"] = attempt;
            return result;
        };
        int retries = 0;
        Request pendingPoll;
        fixture.intercept = [&](const Request &request) {
            if (request.path.startsWith("/api/v2/skill-drafts?"))
                Source::json(request, {{"drafts", QJsonArray{}}, {"next_offset", QJsonValue::Null}});
            else if (request.path == "/api/v2/missions/" + MissionId.toUtf8() + "/skill-drafts")
                Source::json(request, draft, 202);
            else if (request.path == path + "/regenerate") {
                ++retries;
                Source::json(request, draft, 202);
            } else if (request.path == path && !retries)
                Source::json(request, completed("skill_generation_insufficient_response"));
            else if (request.path == path) pendingPoll = request;
            else return false;
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowExtractSkillButton"));
        QTRY_VERIFY(ui.find("skillDraftCreateModel") && ui.find("skillDraftCreateModel")->isEnabled());
        QVERIFY(ui.click("skillDraftCreateModel"));
        QTRY_VERIFY(ui.find("skillDraftStatus")->property("text").toString().contains("起草失败"));
        QVERIFY(ui.click("skillDraftRetry"));
        QTRY_COMPARE(retries, 1);
        QTRY_VERIFY(pendingPoll.socket);
        const QString localEdit = "Keep the developer diagnosis";
        QVERIFY(ui.find("skillDraftBody")->isEnabled());
        ui.find("skillDraftBody")->setProperty("text", localEdit);
        const auto ready = completed("skill_generation_ready_response");
        Source::json(pendingPoll, ready);
        const auto suggestion = ready["latest_attempt"].toObject()["suggestion"].toObject();
        QTRY_VERIFY(ui.find("skillDraftSuggestion")->isVisible());
        QVERIFY(ui.find("skillDraftSuggestion")->property("text").toString().contains(suggestion["conclusion"].toString()));
        QCOMPARE(ui.find("skillDraftBody")->property("text").toString(), localEdit);
        QVERIFY(ui.find("skillDraftSave")->isEnabled());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void reopenedSkillEditorIgnoresEarlierResponse()
    {
        Fixture fixture;
        fixture.setPhase("failed", "");
        Request held;
        int listings = 0;
        fixture.intercept = [&](const Request &request) {
            if (!request.path.startsWith("/api/v2/skill-drafts?")) return false;
            if (++listings == 1) held = request;
            else Source::json(request, {{"drafts", QJsonArray{}}, {"next_offset", QJsonValue::Null}});
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowExtractSkillButton"));
        QTRY_VERIFY(held.socket);
        // Close the editor while the read is still in flight. Both openings
        // share the same controller, backend and Mission identity.
        ui.window->setProperty("agentMode", false);
        QTRY_VERIFY(!ui.find("skillDraftNote") || !ui.find("skillDraftNote")->isVisible());
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QVERIFY(ui.click("workflowExtractSkillButton"));
        QTRY_COMPARE(listings, 2);
        QTRY_VERIFY(ui.find("skillDraftCreateManual") && ui.find("skillDraftCreateManual")->isEnabled());
        const QString note = "Second editor note";
        ui.find("skillDraftNote")->setProperty("text", note);
        Source::json(held, {{"detail", "Not Found"}}, 404);
        QTRY_VERIFY(!held.socket);
        QCOMPARE(ui.find("skillDraftNote")->property("text").toString(), note);
        QVERIFY(!ui.find("skillDraftError") || !ui.find("skillDraftError")->isVisible());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void skillLibraryOnLegacyBackend()
    {
        Fixture fixture;
        fixture.intercept = [](const Request &request) {
            if (!request.path.startsWith("/api/v2/skills?") && request.path != "/api/v2/skills") return false;
            Source::json(request, {{"detail", "Not Found"}}, 404);
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QVERIFY(ui.click("workbenchSkillLibraryButton"));
        QTRY_VERIFY(ui.find("skillDraftError") && ui.find("skillDraftError")->isVisible());
        QVERIFY(ui.find("skillDraftError")->property("text").toString().contains("后端"));
        QVERIFY(ui.missions.error().isEmpty());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void automaticCmakeSourceTravelsWithCreate_data()
    {
        QTest::addColumn<QString>("directory");
        QTest::newRow("repository-root") << QString(".");
        QTest::newRow("single-project") << QString("client");
    }
    void automaticCmakeSourceTravelsWithCreate()
    {
        QFETCH(QString, directory);
        Fixture fixture;
        fixture.intercept = [&](const Request &r) {
            if (r.path != "/api/v2/missions/preview") return false;
            Source::json(r, {{"preview_token", QString(64, 'b')}, {"base_commit", QString(40, 'a')},
                {"source_head", QString(40, 'a')}, {"baseline_paths", QJsonArray{}}, {"changed_files", QJsonArray{}},
                {"patch", ""}, {"build", QJsonObject{{"cmake_source_dir", directory}}},
                {"cmake_source_dir", directory}, {"cmake_source_candidates", QJsonArray{directory}}});
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", "build project");
        ui.find("missionRepositoryInput")->setProperty("text", "D:/repo");
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY(ui.missions.creationReady());
        QCOMPARE(ui.find("missionCmakeSourceDir")->property("displayText").toString(), directory);
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 1);
        QCOMPARE(fixture.creates.first().value("cmake_source_dir").toString(), directory);
    }
    void cmakeSourceChoiceBindsPreviewAndCreation()
    {
        Fixture fixture;
        QList<QJsonObject> previews;
        fixture.intercept = [&](const Request &r) {
            if (r.path != "/api/v2/missions/preview") return false;
            previews.append(r.body);
            const auto selected = r.body.value("cmake_source_dir");
            QJsonObject reply{{"cmake_source_candidates", QJsonArray{"client", "tools"}},
                {"cmake_source_dir", QJsonValue::Null}, {"preview_token", QJsonValue::Null}, {"build", QJsonValue::Null},
                {"base_commit", QString(40, 'a')}, {"source_head", QString(40, 'a')}, {"baseline_paths", QJsonArray{}},
                {"changed_files", QJsonArray{}}, {"patch", ""}};
            if (selected.isString()) {
                reply["cmake_source_dir"] = selected;
                reply["preview_token"] = QString::number(previews.size()).rightJustified(64, '0');
                reply["build"] = QJsonObject{{"cmake_source_dir", selected}};
            }
            Source::json(r, reply);
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", "build client");
        ui.find("missionRepositoryInput")->setProperty("text", "D:/repo");
        QVERIFY(ui.click("missionPreviewButton"));
        auto *choice = ui.find("missionCmakeSourceDir");
        QVERIFY(choice);
        QTRY_COMPARE(choice->property("count").toInt(), 3);
        QVERIFY(!previews.first().contains("cmake_source_dir"));
        QVERIFY(!ui.missions.creationReady());
        QVERIFY(!ui.find("missionCreateButton")->isEnabled());
        QVERIFY(QMetaObject::invokeMethod(choice, "activated", Q_ARG(int, 1)));
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY(ui.missions.creationReady());
        QCOMPARE(previews.last().value("cmake_source_dir").toString(), "client");
        const auto oldToken = ui.missions.creationPreview().value("preview_token");
        QVERIFY(QMetaObject::invokeMethod(choice, "activated", Q_ARG(int, 2)));
        QVERIFY(!ui.missions.creationReady());
        ui.missions.createMission({{"repository_path", "D:/repo"}, {"request", "build tools"},
                                   {"cmake_source_dir", "tools"}, {"preview_token", oldToken}});
        QVERIFY(fixture.creates.isEmpty());
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY(ui.missions.creationReady());
        QCOMPARE(previews.last().value("cmake_source_dir").toString(), "tools");
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 1);
        QCOMPARE(fixture.creates.first().value("cmake_source_dir").toString(), "tools");
        QVERIFY(fixture.creates.first().value("preview_token").toString() != oldToken.toString());
    }
    void skillChoicesFromMainSubmitOnlyCheckedVersions_data()
    {
        QTest::addColumn<bool>("selectSkill");
        QTest::addColumn<bool>("preset");
        QTest::newRow("zero-checked") << false << false;
        QTest::newRow("one-checked") << true << false;
        QTest::newRow("preview-confirms-cmake") << true << true;
    }
    void skillChoicesFromMainSubmitOnlyCheckedVersions()
    {
        QFETCH(bool, selectSkill);
        QFETCH(bool, preset);
        Fixture fixture;
        const auto examples = fixtureJson("protocol/examples.json");
        const auto response = examples.value("skill_recommendations_response").toObject();
        const auto candidate = response.value("recommendations").toArray().first().toObject();
        const auto identity = examples.value("mission_create_with_skills_request").toObject()
                                  .value("selected_skills").toArray().first();
        QList<QJsonObject> recommendations;
        int previews = 0, discards = 0;
        fixture.intercept = [&](const Request &request) {
            if (request.path == "/api/v2/skills/recommendations" && request.method == "POST") {
                recommendations.append(request.body);
                Source::json(request, response);
                return true;
            }
            if (request.path == "/api/v2/missions/preview") {
                ++previews;
                if (preset) {
                    Source::json(request, {{"preview_token", QString(64, 'c')}, {"base_commit", QString(40, 'a')},
                        {"source_head", QString(40, 'a')}, {"baseline_paths", QJsonArray{}}, {"changed_files", QJsonArray{}},
                        {"patch", ""}, {"build", QJsonObject{{"source", "preset"}, {"configure_preset", "release"}}}});
                    return true;
                }
            }
            if (request.method == "DELETE" && request.path.startsWith("/api/v2/missions/previews/")) ++discards;
            return false;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        const QString description = "保存成功但列表仍显示旧值";
        auto *prompt = ui.find("missionRequestInput");
        QVERIFY(prompt);
        prompt->setProperty("text", "保存");
        prompt->setProperty("text", description);
        ui.find("missionRepositoryInput")->setProperty("text", "D:/fixture/Qt");
        ui.find("missionTaskType")->setProperty("currentIndex", 1);
        QTRY_VERIFY(ui.find("missionSkillChoice"));
        auto *choice = ui.find("missionSkillChoice");
        QVERIFY(choice->isVisible());
        QVERIFY(!choice->property("checked").toBool());
        QVERIFY(choice->property("text").toString().contains(candidate.value("name").toString()));
        QVERIFY(choice->property("text").toString().contains("1"));
        QVERIFY(ui.find("missionSkillReasons")->property("text").toString()
                    .contains(candidate.value("reasons").toArray().first().toString()));
        auto *summary = ui.find("missionSkillSummary");
        QVERIFY(summary && !summary->isVisible());
        QVERIFY(ui.click("missionSkillSummaryToggle"));
        QTRY_VERIFY(summary->isVisible());
        QCOMPARE(summary->property("text").toString(), candidate.value("summary").toString());
        QCOMPARE(recommendations.size(), 1);
        const auto body = recommendations.first();
        QCOMPARE(body.value("description").toString(), description);
        QCOMPARE(body.value("task_type").toString(), QString("bug_fix"));
        QVERIFY(!body.contains("repository_path"));
        QVERIFY(body.value("project_tags").toArray().isEmpty());
        QCOMPARE(previews, 0);
        if (preset) {
            QVERIFY(ui.click(choice));
            QVERIFY(choice->property("checked").toBool());
        }
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY(ui.missions.creationReady());
        if (preset) {
            QTRY_COMPARE(recommendations.size(), 2);
            QCOMPARE(recommendations.last().value("project_tags").toArray(), QJsonArray{"cmake"});
            QTRY_VERIFY(ui.find("missionSkillChoice"));
            choice = ui.find("missionSkillChoice");
            QVERIFY(!choice->property("checked").toBool());
        }
        const auto token = ui.missions.creationPreview().value("preview_token").toString();
        if (selectSkill) {
            QVERIFY(ui.click(choice));
            QTRY_VERIFY(ui.find("missionSkillChoice")->property("checked").toBool());
            if (!preset) QVERIFY(ui.find("missionSkillSummary")->isVisible());
        }
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 1);
        const auto posted = fixture.creates.first();
        QCOMPARE(posted.value("request").toString(), description);
        QCOMPARE(posted.value("preview_token").toString(), token);
        if (selectSkill) QCOMPARE(posted.value("selected_skills").toArray(), QJsonArray{identity});
        else QVERIFY(!posted.contains("selected_skills"));
        QCOMPARE(previews, 1);
        QCOMPARE(discards, 0);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void thirdSkillChoiceIsDisabledUntilOneIsDeselected()
    {
        Fixture fixture;
        const auto example = fixtureJson("protocol/examples.json").value("skill_recommendations_response").toObject();
        auto skill = example.value("recommendations").toArray().first().toObject();
        QJsonArray choices;
        for (const auto *id : {"first", "second", "third"}) {
            skill["skill_id"] = id;
            choices.append(skill);
        }
        fixture.intercept = [&](const Request &request) {
            if (request.path != "/api/v2/skills/recommendations") return false;
            Source::json(request, {{"recommendations", choices}});
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", "Review these changes");
        QTRY_VERIFY(ui.find("missionSkillChoice", "skillId", "third"));
        auto *first = ui.find("missionSkillChoice", "skillId", "first");
        auto *third = ui.find("missionSkillChoice", "skillId", "third");
        QVERIFY(ui.click(first));
        QVERIFY(ui.click(ui.find("missionSkillChoice", "skillId", "second")));
        QTRY_VERIFY(!third->isEnabled());
        QVERIFY(!third->property("checked").toBool());
        QVERIFY(ui.click(first));
        QTRY_VERIFY(third->isEnabled());
    }
    void rejectedSkillSelectionPreservesDraft_data()
    {
        QTest::addColumn<bool>("legacy");
        QTest::newRow("version-conflict") << false;
        QTest::newRow("backend-rejects-selected-field") << true;
    }
    void rejectedSkillSelectionPreservesDraft()
    {
        QFETCH(bool, legacy);
        Fixture fixture;
        const auto examples = fixtureJson("protocol/examples.json");
        const auto offered = examples.value("skill_recommendations_response").toObject();
        auto candidate = offered.value("recommendations").toArray().first().toObject();
        QList<QJsonObject> attempts;
        fixture.intercept = [&](const Request &request) {
            if (request.path == "/api/v2/skills/recommendations") {
                if (attempts.isEmpty()) Source::json(request, offered);
                else if (legacy) Source::json(request, {{"error", QJsonObject{{"code", "route_not_found"},
                    {"message", "Route not found"}, {"details", QJsonArray{}}, {"task_id", QJsonValue::Null}}}}, 404);
                else {
                    candidate["version"] = 2;
                    candidate["content_sha256"] = QString(64, 'd');
                    Source::json(request, {{"recommendations", QJsonArray{candidate}}});
                }
                return true;
            }
            if (request.path == "/api/v2/missions" && request.method == "POST") {
                attempts.append(request.body);
                if (attempts.size() > 1) return false;
                auto error = examples.value("mission_skill_selection_changed_error").toObject();
                if (legacy) {
                    auto detail = error.value("error").toObject();
                    detail["code"] = "invalid_request";
                    detail["message"] = "Request does not match the v2 schema";
                    error["error"] = detail;
                }
                Source::json(request, error, legacy ? 422 : 409);
                return true;
            }
            return false;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        const QString description = "保存成功但列表仍显示旧值";
        const QString repository = "D:/fixture/repository";
        auto *prompt = ui.find("missionRequestInput");
        auto *repo = ui.find("missionRepositoryInput");
        prompt->setProperty("text", description);
        repo->setProperty("text", repository);
        QTRY_VERIFY(ui.find("missionSkillChoice"));
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionBaselineFile"));
        QVERIFY(!ui.missions.creationReady());
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY(ui.missions.creationReady());
        auto *confirmation = ui.find("missionBaselineConfirmation");
        QVERIFY(ui.click(confirmation));
        const auto firstToken = ui.missions.creationPreview().value("preview_token").toString();
        QVERIFY(ui.click("missionSkillChoice"));
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_VERIFY(!ui.missions.creationError().isEmpty());
        QVERIFY(ui.find("missionCreationError")->isVisible());
        QVERIFY(prompt->isVisible());
        QCOMPARE(prompt->property("text").toString(), description);
        QCOMPARE(repo->property("text").toString(), repository);
        if (legacy) {
            QTRY_VERIFY(!ui.missions.recommendationError().isEmpty());
            QVERIFY(!ui.find("missionSkillChoice"));
            QVERIFY(ui.missions.creationReady());
            QVERIFY(confirmation->property("checked").toBool());
        } else {
            QVERIFY(!ui.missions.creationReady());
            QVERIFY(!confirmation->property("checked").toBool());
            QVERIFY(!ui.find("missionCreateButton")->isEnabled());
            QTRY_VERIFY(ui.find("missionSkillChoice") && ui.find("missionSkillChoice")->property("text").toString().contains("v2"));
            QVERIFY(!ui.find("missionSkillChoice")->property("checked").toBool());
            QVERIFY(ui.click("missionSkillChoice"));
            QVERIFY(ui.click("missionPreviewButton"));
            QTRY_VERIFY(ui.missions.creationReady());
            QVERIFY(!confirmation->property("checked").toBool());
            QVERIFY(!ui.find("missionCreateButton")->isEnabled());
            QVERIFY(ui.click(confirmation));
        }
        QCOMPARE(attempts.size(), 1);
        const auto retryToken = ui.missions.creationPreview().value("preview_token").toString();
        QCOMPARE(retryToken == firstToken, legacy);
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 1);
        QCOMPARE(attempts.size(), 2);
        QCOMPARE(attempts.first().value("preview_token").toString(), firstToken);
        QCOMPARE(attempts.last().value("preview_token").toString(), retryToken);
        QCOMPARE(attempts.last().value("baseline_paths").toArray(), QJsonArray{"main.cpp"});
        QVERIFY(attempts.last().value("baseline_confirmed").toBool());
        QCOMPARE(attempts.first().value("selected_skills").toArray().first().toObject().value("version").toInt(), 1);
        if (legacy) QVERIFY(!attempts.last().contains("selected_skills"));
        else {
            const QJsonObject updated{{"skill_id", candidate.value("skill_id")}, {"version", 2},
                                      {"content_sha256", candidate.value("content_sha256")}};
            QCOMPARE(attempts.last().value("selected_skills").toArray(), QJsonArray{updated});
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void skillHistoryFromMainLoadsFrozenUsageOnDemand_data()
    {
        QTest::addColumn<QString>("status");
        QTest::newRow("active") << QString("running");
        QTest::newRow("history") << QString("succeeded");
    }
    void skillHistoryFromMainLoadsFrozenUsageOnDemand()
    {
        QFETCH(QString, status);
        Fixture fixture;
        fixture.setPhase(status, status == "running" ? "implementer" : "");
        auto usage = fixtureJson("protocol/examples.json").value("mission_skills_response").toObject();
        usage["task_id"] = MissionId;
        int usageReads = 0;
        fixture.intercept = [&](const Request &request) {
            if (request.path.startsWith("/api/v2/missions?")) {
                Source::json(request, {{"items", QJsonArray{fixture.mission}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
                return true;
            }
            if (request.method == "GET" && request.path == "/api/v2/missions/" + MissionId.toUtf8() + "/skills") {
                ++usageReads;
                Source::json(request, usage);
                return true;
            }
            return false;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QTRY_VERIFY(ui.find("missionTaskRow", "taskId", MissionId));
        QVERIFY(ui.click(ui.find("missionTaskRow", "taskId", MissionId)));
        QTRY_VERIFY(ui.missions.synchronized());
        QCOMPARE(usageReads, 0);
        QVERIFY(ui.click("workflowSkillHistoryButton"));
        QTRY_COMPARE(usageReads, 1);
        QTRY_VERIFY(ui.find("missionSkillHistoryText") && ui.find("missionSkillHistoryText")->isVisible());
        auto *history = ui.find("missionSkillHistoryText");
        for (const auto &selected : usage.value("selected_skills").toArray()) {
            const auto skill = selected.toObject();
            QTRY_VERIFY(history->property("text").toString().contains(
                skill.value("skill_id").toString() + " · v" + QString::number(skill.value("version").toInt())));
            QVERIFY(history->property("text").toString().contains(skill.value("content_sha256").toString()));
        }
        const auto text = history->property("text").toString();
        QVERIFY(text.contains("已提供给模型 · 分析问题根因 · 第 1 次尝试"));
        QVERIFY(text.contains("尚无提供给模型的记录"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void missionMcpChoicesRequireExplicitReadOnlyAnnotation()
    {
        Fixture fixture; Ui ui(fixture); QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton")); QTRY_VERIFY(!ui.mcp.missionLoading());
        QCOMPARE(ui.mcp.missionChoices().size(), 1);
        QVERIFY(ui.click("missionAdvancedToggle"));
        QVERIFY(ui.find("missionMcpChoice", "serverId", McpId));
        QVERIFY(!ui.find("missionMcpChoice", "serverId", Validation0));
        // compatible=true and effect=read cannot substitute for the tool annotation.
        QVERIFY(!ui.find("missionMcpChoice", "serverId", Validation1));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void mcpSelectionRefreshFailureRemovesStaleGrant()
    {
        Fixture fixture; Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n'))); QVERIFY(ui.click("agentWorkbenchModeButton"));
        QTRY_VERIFY(!ui.mcp.missionLoading());
        QVERIFY(ui.click("missionAdvancedToggle"));
        auto *choice = ui.find("missionMcpChoice", "serverId", McpId); QVERIFY(choice); QVERIFY(ui.click(choice));
        fixture.intercept = [](const Request &request) {
            if (request.path != "/api/v1/mcp/servers") return false;
            Source::json(request, {{"error", QJsonObject{{"code", "mcp_unavailable"}, {"message", "fixture unavailable"}}}}, 503);
            return true;
        };
        QVERIFY(ui.click("missionMcpRefresh")); QTRY_VERIFY(!ui.mcp.missionLoading());
        QVERIFY(!ui.mcp.missionError().isEmpty()); QCOMPARE(ui.mcp.missionChoices().size(), 0);
        QVERIFY(ui.find("missionMcpAvailability")->property("text").toString().contains("服务暂不可用"));
        auto *ragChoice = ui.find("missionUseRag"); QVERIFY(ragChoice); QVERIFY(ragChoice->property("checked").toBool());
        QVERIFY(ui.click(ragChoice)); QVERIFY(!ragChoice->property("checked").toBool());
        QVERIFY(ui.rag.useForTasks()); // A per-task choice does not rewrite the global default.
        ui.find("missionRequestInput")->setProperty("text", "Continue with repository tools");
        ui.find("missionRepositoryInput")->setProperty("text", "D:/fixture/repository");
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionCreateButton")); QTRY_COMPARE(fixture.creates.size(), 1);
        QVERIFY(fixture.creates.first().value("mcp_server_ids").toArray().isEmpty());
        QVERIFY(!fixture.creates.first().value("use_rag").toBool());
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowToolContextToggle"));
        QVERIFY(ui.find("missionToolContext")->property("text").toString().contains("MCP：未选择"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void missionToolsFromMainUsesFrozenSelection()
    {
        Fixture fixture; Ui ui(fixture);
        const auto backend = qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_URL");
        const auto serverId = backend.isEmpty() ? McpId : qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_MCP_ID");
        const auto repository = backend.isEmpty() ? QString("D:/fixture/repository") : qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_REPOSITORY");
        const auto restoredTask = qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_TASK_ID");
        const auto toolName = qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_TOOL_NAME", "lookup");
        if (!backend.isEmpty()) {
            QVERIFY(!serverId.isEmpty()); QVERIFY(!repository.isEmpty());
            ui.tasks.setBaseUrl(QUrl(backend)); ui.missions.setBaseUrl(QUrl(backend));
        }
        ui.rag.setUseForTasks(false);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QTRY_VERIFY_WITH_TIMEOUT(!ui.mcp.missionLoading(), 15000);
        QVERIFY2(ui.mcp.missionError().isEmpty(), qPrintable(ui.mcp.missionError()));
        if (restoredTask.isEmpty()) {
            QVERIFY(ui.click("missionAdvancedToggle"));
            if (backend.isEmpty()) QCOMPARE(ui.mcp.missionChoices().size(), 1);
            auto *choice = ui.find("missionMcpChoice", "serverId", serverId); QVERIFY(choice);
            QVERIFY(choice->property("text").toString().contains(toolName));
            QVERIFY(!choice->property("checked").toBool()); QVERIFY(ui.click(choice));
            auto *rag = ui.find("missionUseRag"); QVERIFY(rag); QVERIFY(!rag->property("checked").toBool()); QVERIFY(ui.click(rag));
            QVERIFY(!ui.rag.useForTasks());
            ui.find("missionRequestInput")->setProperty("text", "Inspect selected local tools and current source");
            ui.find("missionRepositoryInput")->setProperty("text", repository);
            QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY_WITH_TIMEOUT(ui.missions.creationReady(), 20000);
            QVERIFY(ui.click("missionCreateButton")); QTRY_VERIFY_WITH_TIMEOUT(!ui.missions.taskId().isEmpty(), 20000);
            if (backend.isEmpty()) {
                QCOMPARE(fixture.creates.size(), 1);
                QCOMPARE(fixture.creates.first().value("mcp_server_ids").toArray(), QJsonArray{serverId});
                QVERIFY(fixture.creates.first().value("use_rag").toBool());
            }
        } else {
            QTRY_VERIFY_WITH_TIMEOUT(!ui.missions.historyLoading(), 15000);
            auto *row = ui.find("missionTaskRow", "taskId", restoredTask); QVERIFY(row); QVERIFY(ui.click(row));
        }
        const bool expectedMcpUsed = qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_EXPECT_MCP_USED", "1") == "1";
        QTRY_VERIFY_WITH_TIMEOUT(ui.missions.snapshot().value("tool_context").toMap().value("mcp").toMap().value("used").toBool() == expectedMcpUsed
            && ui.missions.synchronized(), 30000);
        if (qEnvironmentVariableIsSet("FORGEPILOT_MISSION_TOOLS_EXPECT_RAG_USED"))
            QTRY_COMPARE_WITH_TIMEOUT(ui.missions.snapshot().value("tool_context").toMap().value("rag").toMap().value("used").toBool(),
                qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_EXPECT_RAG_USED") == "1", 30000);
        const auto snapshot = QJsonObject::fromVariantMap(ui.missions.snapshot());
        QVERIFY(snapshot.value("use_rag").toBool()); QCOMPARE(snapshot.value("mcp_server_ids").toArray(), QJsonArray{serverId});
        QVERIFY(snapshot.value("tool_context").toObject().value("rag").toObject().value("requested").toBool());
        auto *context = ui.find("missionToolContext"); QVERIFY(context); QVERIFY(!context->isVisible());
        QVERIFY(ui.click("workflowToolContextToggle")); QTRY_VERIFY(context->isVisible());
        QTRY_VERIFY(context->property("text").toString().contains(toolName));
        if (backend.isEmpty()) {
            QVERIFY(context->property("text").toString().contains("vector_unavailable"));
            QVERIFY(context->property("text").toString().contains("clangd_unavailable"));
            ui.rag.setUseForTasks(false);
            QVERIFY(ui.missions.snapshot().value("use_rag").toBool());
            ui.missions.clearSelection(); ui.missions.selectMission(MissionId);
            QTRY_VERIFY(ui.missions.synchronized());
            QVERIFY(ui.missions.snapshot().value("use_rag").toBool());
        }
        const auto expectedFallback = qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_EXPECTED_FALLBACK");
        if (!expectedFallback.isEmpty()) QTRY_VERIFY(context->property("text").toString().contains(expectedFallback));
        const auto output = qEnvironmentVariable("FORGEPILOT_MISSION_TOOLS_OUTPUT");
        if (!output.isEmpty()) {
            QVERIFY(QDir().mkpath(output)); QFile evidence(output + "/mission-tools-qt-snapshot.json");
            QVERIFY(evidence.open(QIODevice::WriteOnly)); evidence.write(QJsonDocument(QJsonObject::fromVariantMap(ui.missions.snapshot())).toJson());
            ui.window->update(); QTest::qWait(80); QVERIFY(ui.window->grabWindow().save(output + "/mission-tools-main.png"));
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void legacyWorkModePreviewsBaselineBeforeCreatingMission_data()
    {
        QTest::addColumn<bool>("switchChat");
        QTest::newRow("same-repository") << false;
        QTest::newRow("other-repository") << true;
    }
    void legacyWorkModePreviewsBaselineBeforeCreatingMission()
    {
        QFETCH(bool, switchChat);
        const QString nextRepository = switchChat ? "D:/fixture/other" : "D:/fixture/repository";
        Fixture fixture;
        fixture.intercept = [](const Request &request) {
            const bool other = request.path == "/api/v1/conversations/" + B.toUtf8();
            if(other || request.path == "/api/v1/conversations/" + A.toUtf8()) {
                Source::json(request, {{"conversation_id", other ? B : A}, {"title", "旧工作对话"},
                    {"repository_path", other ? "D:/fixture/other" : "D:/fixture/repository"}, {"messages", QJsonArray{}}});
                return true;
            }
            return false;
        };
        Ui ui(fixture); QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        ui.conversations.selectConversation(A); QTRY_VERIFY(!ui.conversations.loading());
        ui.conversations.setMode("task");
        auto *prompt = ui.find("conversationPrompt");
        QVERIFY(prompt);
        prompt->setProperty("text", "旧入口的新代码任务");
        QVERIFY(ui.click("sendMessageButton"));
        QCOMPARE(fixture.creates.size(), 0);
        QTRY_COMPARE(ui.find("missionRequestInput")->property("text").toString(), QString("旧入口的新代码任务"));
        QTRY_COMPARE(ui.find("missionRepositoryInput")->property("text").toString(), QString("D:/fixture/repository"));
        QVERIFY(!ui.find("missionCreateButton")->isEnabled());
        QVERIFY(ui.click(ui.find("missionPreviewButton"))); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.find("missionBaselineSummary")->property("text").toString().contains(QString(40, 'a')));
        QVERIFY(ui.click("missionBaselineFile"));
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionAdvancedToggle"));
        QVERIFY(ui.click(ui.find("missionMcpChoice", "serverId", McpId)));
        QVERIFY(ui.click("missionUseRag"));
        QVERIFY(ui.click("freeChatModeButton"));
        if (switchChat) {
            ui.conversations.selectConversation(B);
            QTRY_COMPARE(ui.conversations.repositoryPath(), nextRepository);
        }
        ui.conversations.setMode("task"); ui.conversations.sendMessage("聊天中的下一项需求");
        QCOMPARE(ui.find("missionRequestInput")->property("text").toString(), QString("聊天中的下一项需求"));
        QCOMPARE(ui.find("missionRepositoryInput")->property("text").toString(), nextRepository);
        QVERIFY(ui.missions.creationPreview().isEmpty());
        QVERIFY(!ui.find("missionCreateButton")->isEnabled());
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(!ui.find("missionBaselineFile")->property("checked").toBool());
        QVERIFY(ui.click(ui.find("missionCreateButton")));
        QTRY_COMPARE(fixture.creates.size(), 1);
        QTRY_COMPARE(ui.missions.taskId(), MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.window->property("agentMode").toBool());
        QCOMPARE(ui.conversations.mode(), QString("chat"));
        QCOMPARE(fixture.creates.first().value("repository_path").toString(), nextRepository);
        QCOMPARE(fixture.creates.first().value("request").toString(), QString("聊天中的下一项需求"));
        QCOMPARE(fixture.creates.first().value("mcp_server_ids"), QJsonValue(QJsonArray{}));
        QCOMPARE(fixture.creates.first().value("use_rag"), QJsonValue(ui.rag.useForTasks()));
        for(const auto &request:fixture.source.requests)
            if(request.method == "POST") QVERIFY(request.path == "/api/v2/missions" || request.path == "/api/v2/missions/preview"
                || request.path == "/api/v2/skills/recommendations");
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void convertedChatDraftCreatesMissionWithoutHistory()
    {
        Fixture fixture; Ui ui(fixture, 1600, 1400);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        auto *prompt=ui.find("conversationPrompt"); QVERIFY(prompt);
        prompt->setProperty("text", "选定的任务文本");
        QTRY_VERIFY(ui.find("convertDraftToAgentTaskButton")->isVisible());
        QVERIFY(ui.click(ui.find("convertDraftToAgentTaskButton")));
        auto *input=ui.find("missionRequestInput"); QVERIFY(input);
        QTRY_COMPARE(input->property("text").toString(), QString("选定的任务文本"));
        QCOMPARE(fixture.creates.size(), 0);
        auto *repository=ui.find("missionRepositoryInput"); QVERIFY(repository);
        input->setProperty("text", "编辑中的任务需求");
        repository->setProperty("text", "D:/fixture/repository");
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionBaselineFile"));
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionBaselineConfirmation"));

        QVERIFY(ui.click("freeChatModeButton"));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QCOMPARE(input->property("text").toString(), QString("编辑中的任务需求"));
        QCOMPARE(repository->property("text").toString(), QString("D:/fixture/repository"));
        QVERIFY(ui.find("missionCreateButton")->isEnabled());

        QVERIFY(ui.click("freeChatModeButton"));
        QVERIFY(ui.click("convertDraftToAgentTaskButton"));
        QCOMPARE(input->property("text").toString(), QString("选定的任务文本"));
        QVERIFY(repository->property("text").toString().isEmpty());
        QVERIFY(ui.missions.creationPreview().isEmpty());
        QVERIFY(!ui.find("missionCreateButton")->isEnabled());

        repository->setProperty("text", "D:/fixture/other");
        QVERIFY(ui.click("missionAdvancedToggle"));
        QVERIFY(ui.click(ui.find("missionMcpChoice", "serverId", McpId)));
        QVERIFY(ui.click("missionUseRag"));
        repository->setProperty("text", "D:/fixture/repository");
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 1);
        QVERIFY(fixture.creates.first().value("baseline_paths").toArray().isEmpty());
        QCOMPARE(fixture.creates.first().value("mcp_server_ids"), QJsonValue(QJsonArray{}));
        QCOMPARE(fixture.creates.first().value("use_rag"), QJsonValue(ui.rag.useForTasks()));
        QCOMPARE(fixture.creates.first().value("request").toString(), QString("选定的任务文本"));
        QVERIFY(!fixture.creates.first().contains("conversation_id"));
        QCOMPARE(ui.conversations.mode(), QString("chat"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void createsMissionAndCollapsesDemandWithoutLosingRequest()
    {
        Fixture fixture; Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QVERIFY(!page->property("demandCollapsed").toBool());
        auto *request = ui.find("missionRequestInput"); QVERIFY(request);
        auto *repository = ui.find("missionRepositoryInput"); QVERIFY(repository);
        QVERIFY(request->setProperty("text", "修复窗口关闭后后台任务仍运行"));
        QVERIFY(repository->setProperty("text", "D:/fixture/repository"));
        auto *create = ui.find("missionCreateButton"); QVERIFY(create);
        QVERIFY(!create->isEnabled());
        QVERIFY(ui.click(ui.find("missionPreviewButton"))); QTRY_VERIFY(ui.missions.creationReady());
        QTRY_VERIFY(create->isEnabled());
        QVERIFY(ui.click(create));
        QTRY_COMPARE(ui.missions.taskId(), MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(page->property("demandCollapsed").toBool());
        QCOMPARE(fixture.creates.size(), 1);
        QCOMPARE(fixture.creates.first().value("request").toString(), QString("修复窗口关闭后后台任务仍运行"));
        QCOMPARE(fixture.creates.first().value("repository_path").toString(), QString("D:/fixture/repository"));
        QVERIFY(ui.click("workflowDemandToggle"));
        QTRY_VERIFY(!page->property("demandCollapsed").toBool());
        QCOMPARE(request->property("text").toString(), QString("修复窗口关闭后后台任务仍运行"));
        QVERIFY(ui.click("workflowDemandToggle"));
        QTRY_VERIFY(page->property("demandCollapsed").toBool());
        QCOMPARE(fixture.creates.size(), 1);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void draftToolsSurviveFailedCreateAndResetForNextMission()
    {
        Fixture fixture;
        QJsonObject failedRequest;
        fixture.intercept = [&](const Request &request) {
            if (request.path != "/api/v2/missions" || request.method != "POST" || !failedRequest.isEmpty())
                return false;
            failedRequest = request.body;
            Source::json(request, {{"error", QJsonObject{{"code", "preview_stale"}, {"message", "Refresh the preview"}}}}, 409);
            return true;
        };
        Ui ui(fixture);
        ui.rag.setUseForTasks(false);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowDemandToggle"));
        auto *prompt = ui.find("missionRequestInput"); QVERIFY(prompt);
        prompt->setProperty("text", "Task A");
        ui.find("missionRepositoryInput")->setProperty("text", "D:/fixture/repository");
        QTRY_VERIFY(!ui.mcp.missionLoading());
        QVERIFY(ui.click("missionAdvancedToggle"));
        QVERIFY(ui.click(ui.find("missionMcpChoice", "serverId", McpId)));
        QVERIFY(ui.click("missionUseRag"));
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("workflowDemandToggle"));
        QVERIFY(ui.click("workflowDemandToggle"));
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_VERIFY(!ui.missions.creationError().isEmpty());
        QCOMPARE(failedRequest.value("mcp_server_ids"), QJsonValue(QJsonArray{McpId}));
        QCOMPARE(failedRequest.value("use_rag"), QJsonValue(true));

        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 1);
        QCOMPARE(fixture.creates.first().value("request"), QJsonValue("Task A"));
        QCOMPARE(fixture.creates.first().value("mcp_server_ids"), failedRequest.value("mcp_server_ids"));
        QCOMPARE(fixture.creates.first().value("use_rag"), failedRequest.value("use_rag"));
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowDemandToggle"));
        prompt->setProperty("text", "Task B");
        QVERIFY(ui.click("missionPreviewButton")); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_COMPARE(fixture.creates.size(), 2);
        const auto next = fixture.creates.last();
        QCOMPARE(next.value("request"), QJsonValue("Task B"));
        QCOMPARE(next.value("repository_path"), failedRequest.value("repository_path"));
        QCOMPARE(next.value("mcp_server_ids"), QJsonValue(QJsonArray{}));
        QCOMPARE(next.value("use_rag"), QJsonValue(false));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void selectedFilesRequirePatchPreviewAndFreshConfirmation()
    {
        Fixture fixture; Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", "使用选定的源码改动");
        ui.find("missionRepositoryInput")->setProperty("text", "D:/fixture/repository");
        QVERIFY(ui.click(ui.find("missionPreviewButton"))); QTRY_VERIFY(ui.missions.creationReady());
        auto *file=ui.find("missionBaselineFile"); QVERIFY(file);
        QVERIFY(ui.click(file)); QVERIFY(!ui.missions.creationReady());
        QVERIFY(!ui.find("missionCreateButton")->isEnabled());
        QVERIFY(ui.click(ui.find("missionPreviewButton"))); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(ui.find("missionBaselinePatch")->property("text").toString().contains("+selected"));
        auto *confirmation=ui.find("missionBaselineConfirmation"); QVERIFY(confirmation);
        QVERIFY(!confirmation->property("checked").toBool()); QVERIFY(!ui.find("missionCreateButton")->isEnabled());
        QVERIFY(ui.click(confirmation)); QVERIFY(ui.find("missionCreateButton")->isEnabled());
        QVERIFY(ui.click("missionAdvancedToggle"));
        QVERIFY(ui.click(ui.find("missionUsePresets")));
        QVERIFY(!ui.missions.creationReady()); QVERIFY(!confirmation->property("checked").toBool());
        ui.find("missionConfigurePreset")->setProperty("text", "unsupported");
        fixture.intercept=[](const Request &request) {
            if(request.path != "/api/v2/missions/preview" || !request.body.contains("configure_preset")) return false;
            Source::json(request, {{"error", QJsonObject{{"code", "preset_fields"},
                {"message", "test preset output.outputLogFile 不支持迁移到受控构建目录"}, {"details", QJsonArray{}}, {"task_id", QJsonValue::Null}}}}, 422);
            return true;
        };
        QVERIFY(ui.click(ui.find("missionPreviewButton"))); QTRY_VERIFY(!ui.missions.creationError().isEmpty());
        QVERIFY(ui.missions.creationError().contains("output.outputLogFile")); QVERIFY(!ui.find("missionCreateButton")->isEnabled());
        QCOMPARE(fixture.creates.size(), 0);
        QVERIFY(ui.click(ui.find("missionUsePresets")));
        QVERIFY(ui.click(ui.find("missionPreviewButton"))); QTRY_VERIFY(ui.missions.creationReady());
        QVERIFY(!confirmation->property("checked").toBool()); QVERIFY(ui.click(confirmation));
        const auto confirmedToken = ui.missions.creationPreview().value("preview_token").toString();
        QVERIFY(ui.click(ui.find("missionCreateButton"))); QTRY_COMPARE(fixture.creates.size(), 1);
        QCOMPARE(fixture.creates.first().value("baseline_paths").toArray(), QJsonArray{"main.cpp"});
        QCOMPARE(fixture.creates.first().value("baseline_confirmed").toBool(), true);
        QCOMPARE(fixture.creates.first().value("preview_token").toString(), confirmedToken);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void clickedNodeStaysSelectedWhenProgressAdvances()
    {
        Fixture fixture; Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QTRY_COMPARE(page->property("selectedNodeId").toString(), QString("implementer"));
        QVERIFY(ui.capture("workflow-overview-wide"));
        QVERIFY(ui.expandStage("analysis"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "root_cause_analysis"));
        QVERIFY(ui.chooseNode("root_cause_analysis"));
        QTRY_COMPARE(page->property("selectedNodeId").toString(), QString("root_cause_analysis"));
        QVERIFY(page->property("selectionPinned").toBool());
        QVERIFY(page->property("detailsVisible").toBool());
        QVERIFY(ui.find("workflowDetails"));
        QVERIFY(ui.capture("workflow-details-wide"));
        fixture.setPhase("running", "validation_1", 9);
        ui.missions.refresh();
        QTRY_COMPARE(ui.missions.revision(), 9);
        QTRY_VERIFY(ui.missions.synchronized());
        QCOMPARE(page->property("selectedNodeId").toString(), QString("root_cause_analysis"));
        QVERIFY(page->property("selectionPinned").toBool());
        QVERIFY(ui.click("workflowFollowButton"));
        QTRY_VERIFY(!page->property("selectionPinned").toBool());
        QTRY_COMPARE(page->property("selectedNodeId").toString(), QString("validation_1"));
        fixture.setPhase("running", "reviewer_1", 10);
        ui.missions.refresh();
        QTRY_COMPARE(ui.missions.revision(), 10);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_COMPARE(page->property("selectedNodeId").toString(), QString("reviewer_1"));
        QVERIFY(!page->property("selectionPinned").toBool());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void unrelatedSnapshotUpdatesPreserveCommandPosition()
    {
        const QString nodeId = "validation_0";
        Fixture fixture;
        auto artifacts = fixture.artifacts.value("items").toArray();
        for (int i = 0; i < artifacts.size(); ++i) {
            auto artifact = artifacts[i].toObject();
            if (artifact.value("artifact_type") != "ValidationReport") continue;
            auto content = artifact.value("content").toObject();
            auto entries = content.value("commands").toArray();
            auto second = entries.first().toObject();
            second["command_summary"] = "ctest --output-on-failure";
            second["output_summary"] = QString("reader position fixture\n").repeated(1500);
            entries.append(second); content["commands"] = entries;
            artifact["content"] = content; artifacts[i] = artifact;
        }
        fixture.artifacts["items"] = artifacts;
        fixture.setPhase("running", "reviewer_0");
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(ui.find("workflowStage", "stageId", "verification"));
        QVERIFY(ui.expandStage("verification"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", nodeId));
        QVERIFY(ui.chooseNode(nodeId));
        QPointer<QQuickItem> panel = ui.find("workflowArtifactPanel"); QVERIFY(panel);
        QPointer<QQuickItem> selector = ui.find("workflowCommandSelect"); QVERIFY(selector);
        QTRY_COMPARE(selector->property("count").toInt(), 2);
        QVERIFY(ui.click(selector));
        QTest::keyClick(ui.window, Qt::Key_End);
        QTest::keyClick(ui.window, Qt::Key_Return);
        QTRY_COMPARE(panel->property("selectedCommand").toInt(), 1);
        QCOMPARE(selector->property("currentIndex").toInt(), 1);
        QPointer<QQuickItem> output = ui.find("workflowNodeCommandOutput"); QVERIFY(output);
        const QString fullOutput = output->property("value").toString();
        auto *pageText = ui.find("workflowPagedOutput", {}, {}, output);
        QVERIFY(pageText);
        QCOMPARE(pageText->property("text").toString(), fullOutput.left(12000));
        QVERIFY(ui.click(ui.find("workflowNextOutput", {}, {}, output)));
        QTRY_COMPARE(output->property("offset").toInt(), output->property("pageSize").toInt());
        QCOMPARE(pageText->property("text").toString(), fullOutput.mid(12000, 12000));
        QVERIFY(ui.click(ui.find("workflowCopyOutput", {}, {}, output)));
        QTRY_COMPARE(QGuiApplication::clipboard()->text(), fullOutput.mid(12000, 12000));
        const auto offset = output->property("offset").toInt();
        auto *scroll = ui.find("workflowDetailsScroll"); QVERIFY(scroll);
        QPointer<QQuickItem> viewport = qobject_cast<QQuickItem *>(scroll->property("contentItem").value<QObject *>());
        QVERIFY(viewport);
        QTRY_VERIFY(viewport->property("contentHeight").toReal() > viewport->height() + 160);
        QVERIFY(viewport->setProperty("contentY", 160));
        QTRY_COMPARE(viewport->property("contentY").toReal(), 160.0);

        // Only another node progresses. Repeated coherent snapshots must not
        // rebuild this pinned reader or reset its chosen entry, page or scroll.
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        for (int revision = 9; revision <= 10; ++revision) {
            const QString activeNode = revision == 9 ? "repair_1" : "validation_1";
            fixture.setPhase("running", activeNode, revision);
            ui.missions.refresh();
            QTRY_COMPARE(ui.missions.revision(), revision);
            QTRY_VERIFY(ui.missions.synchronized());
            QTRY_COMPARE(ui.missions.graph()->revision(), revision);
            const auto viewHasActiveNode = [&] {
                const auto value = page->property("nodeRecords");
                const auto records = value.metaType() == QMetaType::fromType<QJSValue>()
                    ? value.value<QJSValue>().toVariant().toList() : value.toList();
                for (const auto &record : records) {
                    const auto node = record.toMap();
                    if (node.value("nodeId") == activeNode && node.value("status") == "running") return true;
                }
                return false;
            };
            QTRY_VERIFY(viewHasActiveNode());
            QVERIFY(panel); QVERIFY(selector); QVERIFY(output); QVERIFY(viewport);
            QCOMPARE(ui.find("workflowArtifactPanel"), panel.data());
            QCOMPARE(page->property("selectedNodeId").toString(), nodeId);
            QVERIFY(page->property("selectionPinned").toBool());
            QCOMPARE(panel->property("selectedCommand").toInt(), 1);
            QCOMPARE(selector->property("currentIndex").toInt(), 1);
            QCOMPARE(output->property("offset").toInt(), offset);
            QCOMPARE(viewport->property("contentY").toReal(), 160.0);
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void historyOpensFullFilesAndIgnoresLateFileResponse()
    {
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        fixture.creates.append(QJsonObject{}); // Make this terminal Mission appear in task history.
        const QString path = "src/window.cpp";
        const QStringList before{"void Window::refresh() {", "    readLegacy();", "    retry();", "",
                                 "    updateStatus();", "    renderLegacy();", "}"};
        const QStringList after{"void Window::refresh() {", "    readCurrent();", "", "    updateStatus();",
                                "    renderCurrent();", "    notifyReady();", "}"};
        const auto patch = historicalPatch("src/history.cpp");
        fixture.reviewDetails = {reviewDetail(path, before.join('\n') + '\n', after.join('\n') + '\n'),
            reviewDetail("src/new.cpp", {}, "    init();\n"), reviewDetail("src/empty.cpp", {}, QStringLiteral("")), patch};
        Request late;
        fixture.intercept = [&](const Request &r) {
            if (!r.path.contains("/changes/file?") || QUrlQuery(QUrl::fromEncoded(r.path)).queryItemValue("path", QUrl::FullyDecoded) != "src/new.cpp"
                    || !late.path.isEmpty()) return false;
            late = r;
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        QTRY_VERIFY(ui.find("missionTaskRow", "taskId", MissionId));
        QVERIFY(ui.click(ui.find("missionTaskRow", "taskId", MissionId)));
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(showsText(ui.find("workflowOpenChanges"), "4"));
        QVERIFY(ui.click("workflowOpenChanges"));
        QQuickItem *rows = nullptr;
        QTRY_VERIFY((rows = ui.find("changeReaderRows")) && rows->property("count").toInt() == 8);
        const auto cell = [&](int index, bool old) -> QQuickItem * {
            auto *row = ui.find("changeReaderRow", "index", QString::number(index));
            return row ? ui.find(old ? "changeReaderOldCell" : "changeReaderNewCell", {}, {}, row) : nullptr;
        };
        auto verify = [&](int index, bool old, int number, const QString &code, const QString &marker) {
            auto *item = cell(index, old); QVERIFY(item);
            QCOMPARE(item->property("lineNumber").toInt(), number);
            QCOMPARE(item->property("code").toString(), code);
            QCOMPARE(item->property("marker").toString().trimmed(), marker);
            if (!marker.isEmpty()) {
                const auto fill = item->property("color").value<QColor>();
                QVERIFY(fill.alpha() > 0);
                QVERIFY(old ? fill.red() > fill.green() : fill.green() > fill.red());
            }
        };
        verify(0, true, 1, before[0], ""); verify(0, false, 1, after[0], "");
        verify(1, true, 2, before[1], "−"); verify(1, false, 2, after[1], "+");
        verify(2, true, 3, before[2], "−"); verify(2, false, 0, "", "");
        verify(4, true, 5, before[4], ""); verify(4, false, 4, after[3], "");
        verify(6, true, 0, "", ""); verify(6, false, 6, after[5], "+");
        verify(7, true, 7, before.last(), ""); verify(7, false, 7, after.last(), "");
        QVERIFY(cell(1, true) && cell(1, false));
        QVERIFY(qAbs(cell(1, true)->width() - cell(1, false)->width()) <= 1);
        QCOMPARE(cell(1, true)->mapToScene(QPointF()).y(), cell(1, false)->mapToScene(QPointF()).y());
        QVERIFY(ui.capture("workflow-code-changes-wide"));
        QTRY_VERIFY(cell(1, true) && cell(1, true)->property("jumpTarget").toBool());
        QVERIFY(!ui.find("changeReaderPrevious")->isEnabled());
        QTest::keyClick(ui.window, Qt::Key_F7);
        QTRY_VERIFY(cell(5, false) && cell(5, false)->property("jumpTarget").toBool());
        QVERIFY(!ui.find("changeReaderNext")->isEnabled());
        QTest::keyClick(ui.window, Qt::Key_F7, Qt::ShiftModifier);
        QTRY_VERIFY(cell(1, true) && cell(1, true)->property("jumpTarget").toBool());
        QVERIFY(!ui.find("changeReaderPrevious")->isEnabled());
        QVERIFY(ui.click("changeReaderNext"));
        QVERIFY(cell(5, false) && cell(5, false)->property("jumpTarget").toBool());
        QVERIFY(!ui.find("changeReaderNext")->isEnabled());
        QVERIFY(ui.click("changeReaderPrevious"));
        QVERIFY(cell(1, false) && cell(1, false)->property("jumpTarget").toBool());

        const auto select = [&](const QString &file) { return ui.click(ui.find("changeReaderFile", "path", file)); };
        QVERIFY(select("src/new.cpp"));
        QTRY_VERIFY(!late.path.isEmpty());
        QVERIFY(select("src/empty.cpp"));
        QTRY_VERIFY(showsText(ui.find("workflowCodeChangeReader"), "新增空文件"));
        fixture.serveReview(late);
        QTest::qWait(50);
        QVERIFY(showsText(ui.find("workflowCodeChangeReader"), "新增空文件"));
        QVERIFY(select("src/new.cpp"));
        QTRY_VERIFY(showsText(ui.find("workflowCodeChangeReader"), "此前不存在"));
        QTRY_VERIFY(cell(0, false) && cell(0, false)->property("code") == "    init();");
        verify(0, true, 0, "", ""); verify(0, false, 1, "    init();", "+");
        QVERIFY(select("src/history.cpp"));
        QTRY_VERIFY(showsText(ui.find("changeReaderPatch"), patch.value("unified_diff").toString()));
        auto *reason = ui.find("changeReaderPatchReason");
        QVERIFY(reason && reason->isVisible() && !reason->property("text").toString().isEmpty());
        QVERIFY(ui.click("changeReaderBack"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }

    void pendingDetailFollowsNewComparisonWithSameFileHashes_data()
    {
        QTest::addColumn<bool>("patchOnly");
        QTest::newRow("reuse-full-text") << false;
        QTest::newRow("upgrade-historical-patch") << true;
    }

    void pendingDetailFollowsNewComparisonWithSameFileHashes()
    {
        QFETCH(bool, patchOnly);
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        Request pending;
        int detailReads = 0;
        fixture.intercept = [&](const Request &request) {
            if (!request.path.contains("/changes/file?")) return false;
            if (++detailReads > 1) return false;
            pending = request;
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowOpenChanges"));
        QTRY_VERIFY(!pending.path.isEmpty());

        // Full text is reusable across comparisons. Only a patch needs a new
        // lookup in case the new checkpoint made full text available.
        auto detail = patchOnly ? historicalPatch("src/window.cpp") : fixture.reviewDetails.first().toObject();
        detail["comparison_id"] = fixture.reviewVersion;
        fixture.reviewVersion = QString(64, 'b');
        fixture.reviewDetails.prepend(reviewDetail("src/added.cpp", {}, "added"));
        ui.missions.refresh();
        QTRY_COMPARE(ui.missions.changeReview()->files().size(), 2);
        QVERIFY(ui.missions.changeReview()->loading());
        QCOMPARE(detailReads, 1);
        Source::json(pending, detail);
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "new"));
        QCOMPARE(detailReads, patchOnly ? 2 : 1);
        QVERIFY(!ui.find("changeReaderPatch")->isVisible());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }

    void feedbackUsesRightSourcePositionsAndKeepsDraftAcrossWrites()
    {
        Fixture fixture;
        fixture.setPhase("running", "repair_1");
        const QString path = "src/window.cpp";
        const QString before = "begin\r\nremoved\r\nanchor\r\nold\r\n\r\nend();\r\nreturn;\r\n";
        const QString after = "begin\r\nanchor\r\n// 中文🚀 input\r\n\r\nfinish(é);\r\nreturn;\r\n";
        const QString updated = QString(after).replace("input", "value");
        const QString selected = "value\r\n\r\nfinish(é)";
        const QString requirement = "空输入时直接返回";
        fixture.reviewDetails = {reviewDetail(path, before, after)};
        Request feedback;
        fixture.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/changes/revise")) return false;
            feedback = r;
            auto entry = r.body;
            entry["number"] = 1;
            entry["task_id"] = MissionId;
            entry["selected_text"] = selected;
            fixture.feedbackHistory.append(entry);
            fixture.candidateStatus = "editing";
            fixture.serveReview(r);
            return true;
        };
        Ui ui(fixture, 860, 640);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized() && !fixture.streams.isEmpty());
        QVERIFY(ui.click("workflowOpenChanges"));
        auto *review = ui.missions.changeReview();
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "// 中文🚀 input"));
        auto *action = ui.find("changeReaderRevise");
        QVERIFY(action && !action->isEnabled());
        const auto source = [&](int line) {
            auto *cell = ui.find("changeReaderNewCell", "lineNumber", QString::number(line));
            return cell ? ui.find("changeReaderSource", {}, {}, cell) : nullptr;
        };
        const auto point = [&](int line, int column) {
            auto *text = source(line);
            QRectF rect;
            if (!text || !QMetaObject::invokeMethod(text, "positionToRectangle", Q_RETURN_ARG(QRectF, rect),
                                                    Q_ARG(int, column))) return QPoint();
            return text->mapToScene(QPointF(rect.x(), text->height() / 2)).toPoint();
        };
        const auto drag = [&](QPoint start, QPoint end) {
            QVERIFY(!start.isNull() && !end.isNull());
            QTest::mousePress(ui.window, Qt::LeftButton, Qt::NoModifier, start);
            QTest::mouseMove(ui.window, end);
            QTest::mouseRelease(ui.window, Qt::LeftButton, Qt::NoModifier, end);
        };
        QTRY_VERIFY(source(0) && source(3) && source(5));
        drag(point(0, 0), point(3, 3)); // A left-only deletion cannot start a selection.
        QVERIFY(!action->isEnabled());
        const int column = QString("// 中文🚀 ").size();
        drag(point(3, 3), point(3, column - 1));
        QTRY_VERIFY(action->isEnabled());
        QCOMPARE(source(3)->property("selectedText").toString(), QString("中文🚀"));
        QVERIFY(ui.click(action));
        QTRY_VERIFY(showsText(ui.find("feedbackLines"), "第 3 行"));
        QCOMPARE(ui.find("feedbackCode")->property("text").toString(), QString("中文🚀"));
        auto *editor = ui.find("feedbackRequirement");
        QVERIFY(editor && editor->isEnabled());
        editor->setProperty("text", requirement);
        QVERIFY(!ui.find("feedbackSubmit")->isEnabled());
        QVERIFY(showsText(ui.find("feedbackNotice"), "本轮执行结束"));
        fixture.reviewVersion = QString(64, 'b');
        fixture.reviewDetails = {reviewDetail(path, before, updated)};
        fixture.setPhase("running", "repair_1", 9);
        const auto digest = fixture.reviewDetails.first().toObject().value("after").toObject().value("sha256");
        fixture.sendEvent("workspace.file_changed", "repair_1", {{"path", path}, {"after_sha256", digest}, {"attempt", 1}});
        QTRY_VERIFY(showsText(ui.find("feedbackNotice"), "重新确认选区"));
        QCOMPARE(editor->property("text").toString(), requirement);
        QVERIFY(!ui.find("feedbackSubmit")->isEnabled());
        QVERIFY(ui.capture("workflow-feedback-stale"));
        QVERIFY(ui.click("feedbackReselect"));
        QTRY_VERIFY(!action->isEnabled());
        QVERIFY(feedback.path.isEmpty());
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "// 中文🚀 value"));
        drag(point(5, 9), point(3, column)); // Reverse drag through a real blank line.
        QVERIFY(action->isEnabled());
        QVERIFY(ui.capture("workflow-feedback-selection"));
        QVERIFY(ui.click(action));
        QTRY_VERIFY(showsText(ui.find("feedbackPath"), path));
        QVERIFY(showsText(ui.find("feedbackLines"), "第 3–5 行"));
        QCOMPARE(ui.find("feedbackCode")->property("text").toString(), QString(selected).replace("\r\n", "\n"));
        QCOMPARE(editor->property("text").toString(), requirement);
        fixture.setPhase("succeeded", "", 10);
        review->refresh({});
        QTRY_VERIFY(ui.find("feedbackSubmit")->isEnabled());
        QVERIFY(ui.capture("workflow-feedback-submit"));
        QVERIFY(ui.click("feedbackSubmit"));
        QTRY_COMPARE(review->candidateStatus(), QString("editing"));
        QCOMPARE(feedback.path, "/api/v2/missions/" + MissionId.toUtf8() + "/changes/revise");
        QCOMPARE(feedback.body, QJsonObject({{"candidate_id", QString(64, 'b')}, {"version_id", digest}, {"path", path},
            {"start_line", 3}, {"start_column", column}, {"end_line", 5}, {"end_column", 9}, {"requirement", requirement}}));
        fixture.reviewVersion = QString(64, 'c');
        fixture.reviewDetails = {reviewDetail(path, before, QString(updated).replace("finish(é);", "if (empty) return;"))};
        fixture.candidateStatus = "ready";
        review->refresh({});
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "if (empty) return;"));
        QCOMPARE(ui.find("changeReaderRevise"), action);
        QVERIFY(!action->isEnabled());
        QVERIFY(ui.click("changeReaderFeedbackHistory"));
        QTRY_VERIFY(showsText(ui.find("feedbackHistoryRequirement"), requirement));
        QVERIFY(showsText(ui.find("feedbackCode"), "finish(é)"));
        QVERIFY(ui.capture("workflow-feedback-history"));
        QTest::keyClick(ui.window, Qt::Key_Escape);
        QTRY_VERIFY(!ui.find("feedbackHistoryRequirement") || !ui.find("feedbackHistoryRequirement")->isVisible());
        QVERIFY(ui.find("workflowCodeChangeReader"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }

    void reviewEntryUsesNodeOrTaskScope_data()
    {
        QTest::addColumn<QString>("node");
        QTest::addColumn<QString>("stage");
        QTest::addColumn<QString>("scope");
        QTest::addColumn<bool>("revised");
        QTest::newRow("implementer") << QString("implementer") << QString("implementation") << QString("node") << false;
        QTest::newRow("repair") << QString("repair_1") << QString("verification") << QString("node") << false;
        QTest::newRow("delivery") << QString("delivery_bundle") << QString("delivery") << QString("task") << false;
        QTest::newRow("revised delivery") << QString("delivery_bundle") << QString("delivery") << QString("task") << true;
        QTest::newRow("superseded delivery") << QString("delivery_bundle") << QString("delivery") << QString("node") << true;
    }
    void reviewDecisionsUseDisplayedVersions()
    {
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        const auto added = reviewDetail("src/new.cpp", {}, "added");
        fixture.reviewDetails.append(added);
        QList<QJsonObject> decisions;
        bool conflict = true;
        fixture.intercept = [&](const Request &request) {
            if (!request.path.endsWith("/changes/decision")) return false;
            decisions.append(request.body);
            if (request.body.value("action") == "keep") {
                if (request.body.contains("path")) fixture.keptPaths.insert(request.body.value("path").toString());
                else fixture.keptPaths = {"src/window.cpp", "src/new.cpp"};
            } else if (conflict) {
                conflict = false;
                fixture.reviewVersion = QString(64, 'b');
                fixture.reviewDetails[1] = reviewDetail("src/new.cpp", {}, "changed after click");
                Source::json(request, {{"error", QJsonObject{{"code", "comparison_changed"}, {"message", "Reload"},
                    {"task_id", MissionId}, {"details", QJsonArray{}}}}}, 409);
                return true;
            } else if (request.body.contains("path")) {
                fixture.reviewDetails.removeFirst();
                fixture.reviewVersion = QString(64, 'c');
            } else {
                fixture.candidateStatus = "empty";
                fixture.reviewDetails = {};
                fixture.reviewVersion = QString(64, 'd');
            }
            fixture.serveReview(request);
            return true;
        };
        Ui ui(fixture); QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId); QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage("implementation")); QVERIFY(ui.chooseNode("implementer"));
        QVERIFY(ui.click("workflowNodeOpenChanges"));
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "new"));
        QVERIFY(!ui.find("changeReaderKeepFile")->isVisible());
        QVERIFY(showsText(ui.find("changeReaderScope"), "只读"));
        QVERIFY(ui.click("changeReaderCurrentTask"));
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "new"));
        auto *delivery = ui.missions.delivery();
        delivery->prepare();
        QTRY_VERIFY(delivery->canConfirm());
        QVERIFY(ui.click("changeReaderKeepFile"));
        auto *review = ui.missions.changeReview();
        QTRY_VERIFY(review->selectedKept());
        const auto digest = fixture.reviewDetails.first().toObject().value("after").toObject().value("sha256");
        QCOMPARE(decisions.last(), QJsonObject({{"action", "keep"}, {"path", "src/window.cpp"}, {"version_id", digest}}));
        QVERIFY(!ui.find("changeReaderKeepFile")->isEnabled());
        QVERIFY(delivery->canConfirm());
        QVERIFY(ui.click("changeReaderUndoAll"));
        QTRY_VERIFY(!review->decisionError().isEmpty());
        QCOMPARE(decisions.last(), QJsonObject({{"action", "undo"}, {"candidate_id", QString(64, 'a')}}));
        QTRY_COMPARE(review->files()[1].toMap().value("after_sha256"), fixture.reviewDetails[1].toObject()
            .value("after").toObject().value("sha256").toVariant());
        QVERIFY(review->selectedKept());
        QVERIFY(delivery->preview().isEmpty());
        QVERIFY(ui.click("changeReaderKeepAll"));
        QTRY_VERIFY(review->files()[1].toMap().value("kept").toBool());
        QCOMPARE(decisions.last(), QJsonObject({{"action", "keep"}, {"candidate_id", QString(64, 'b')}}));
        QVERIFY(ui.click("changeReaderUndoFile"));
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "changed after click"));
        QCOMPARE(decisions.last(), QJsonObject({{"action", "undo"}, {"path", "src/window.cpp"}, {"version_id", digest}}));
        QVERIFY(review->selectedKept());
        QVERIFY(ui.click("changeReaderUndoAll"));
        QTRY_VERIFY(review->emptyCandidate());
        QVERIFY(showsText(ui.find("workflowCodeChangeReader"), "无待交付改动"));
        QCOMPARE(review->rows()->count(), 0);
        QVERIFY(ui.click("changeReaderBack"));
        QTRY_VERIFY(showsText(ui.find("workflowPage"), "无待交付改动"));
        QVERIFY(!delivery->candidateValidated());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void reviewRecoversAndPollsAfterOriginalGraphFinishes()
    {
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        fixture.candidateStatus = "applying";
        fixture.reviewDetails.append(reviewDetail("src/new.cpp", {}, "kept after undo"));
        bool resumed = false, retried = false;
        fixture.intercept = [&](const Request &request) {
            if (request.path.endsWith("/changes/decision")) {
                resumed = (request.body == QJsonObject{{"action", "undo"}, {"candidate_id", fixture.reviewVersion}});
                fixture.undoPending = false;
                fixture.reviewDetails.removeFirst();
                fixture.reviewVersion = QString(64, 'b');
                fixture.candidateStatus = "interrupted";
            } else if (request.path.endsWith("/changes/revalidate")) {
                retried = (request.body == QJsonObject{{"candidate_id", fixture.reviewVersion}});
                fixture.candidateStatus = "validating";
            } else return false;
            fixture.serveReview(request);
            return true;
        };
        Ui ui(fixture); QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId); QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowOpenChanges"));
        QTRY_VERIFY(showsText(ui.find("workflowCodeChangeReader"), "正在恢复基线文件"));
        QVERIFY(!ui.find("changeReaderUndoAll")->isEnabled());
        QVERIFY(!ui.find("changeReaderKeepFile")->isEnabled());
        fixture.undoPending = true;
        QTRY_VERIFY(showsText(ui.find("changeReaderUndoAll"), "继续撤销"));
        QVERIFY(ui.click("changeReaderUndoAll"));
        QTRY_VERIFY(resumed);
        QTRY_VERIFY(showsText(ui.find("changeReaderRevalidate"), "重新验证"));
        QVERIFY(ui.click("changeReaderRevalidate"));
        QTRY_VERIFY(retried);
        QTRY_VERIFY(showsText(ui.find("workflowCodeChangeReader"), "本轮执行结束后可撤销"));
        QVERIFY(!ui.find("changeReaderUndoAll")->isEnabled());
        QVERIFY(!ui.missions.delivery()->candidateValidated());
        auto items = fixture.artifacts.value("items").toArray();
        auto revisedBundle = items.last().toObject();
        QCOMPARE(revisedBundle.value("artifact_type"), "DeliveryBundle");
        items.append(fixture.revisionReport("ValidationReport", Validation1));
        revisedBundle["artifact_id"] = B;
        revisedBundle["producer_node"] = "candidate_delivery";
        auto updated = revisedBundle.value("content").toObject();
        updated["changed_files"] = QJsonArray{"src/new.cpp"};
        updated["validation_report_artifact_id"] = Validation1;
        revisedBundle["content"] = updated;
        items.prepend(revisedBundle);
        fixture.artifacts["items"] = items;
        fixture.candidateStatus = "ready";
        QTRY_VERIFY_WITH_TIMEOUT(showsText(ui.find("workflowCodeChangeReader"), "当前候选已通过验证和审查"), 5000);
        QVERIFY(ui.find("changeReaderUndoAll")->isEnabled());
        QVERIFY(ui.click("changeReaderBack"));
        QVERIFY(ui.expandStage("delivery")); QVERIFY(ui.chooseNode("delivery_bundle"));
        QTRY_VERIFY(showsText(ui.find("deliveryPanel"), "src/new.cpp"));
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), "当前候选 · 构建与测试"));
        QVERIFY(showsText(ui.find("workflowDetails"), "当前候选 · 独立审查"));
        QVERIFY(showsText(ui.find("workflowDetails"), "此节点的历史交付包"));
        QVERIFY(!ui.find("workflowRevisionReports")->isVisible());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void failedCandidateKeepsUnbundledReportsReadable()
    {
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        fixture.candidateStatus = "failed";
        auto items = fixture.artifacts.value("items").toArray();
        auto review = fixture.revisionReport("ReviewReport", A);
        auto verdict = review.value("content").toObject();
        verdict["verdict"] = "request_changes";
        verdict["recommend_delivery"] = false;
        review["content"] = verdict;
        items.append(review);
        auto report = fixture.revisionReport("ValidationReport", Validation1);
        auto result = report.value("content").toObject();
        result["status"] = "failed";
        result["tests_failed"] = 1;
        result["failure_classification"] = "code_failure";
        result["summary"] = "Recheck failed on the edited candidate.";
        report["content"] = result;
        items.append(report);
        fixture.artifacts["items"] = items;
        Ui ui(fixture); QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_COMPARE(ui.missions.changeReview()->candidateStatus(), "failed");
        QVERIFY(ui.expandStage("delivery")); QVERIFY(ui.chooseNode("delivery_bundle"));
        QVERIFY(!ui.find("missionDeliveryPreviewButton")->isEnabled());
        QVERIFY(!ui.find("missionDeliveryBundleDetails")->isVisible());
        QVERIFY(ui.click("workflowRevisionReports"));
        auto *choice = ui.find("workflowRevisionReportChoice");
        QVERIFY(choice && choice->isVisible());
        QCOMPARE(choice->property("count").toInt(), 2);
        QVERIFY(choice->property("currentText").toString().contains("2026-10"));
        QVERIFY(choice->property("currentText").toString().contains("失败"));
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), "修订记录（只读） · 构建与测试"));
        QVERIFY(showsText(ui.find("workflowDetails"), result.value("summary").toString()));
        choice->setProperty("currentIndex", 1);
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), "修订记录（只读） · 独立审查"));
        QVERIFY(choice->property("currentText").toString().contains("要求修改"));
        QVERIFY(!showsText(ui.find("workflowDetails"), "request_changes"));
        QVERIFY(ui.click("workflowRevisionReports"));
        QVERIFY(!choice->isVisible());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void reviewEntryUsesNodeOrTaskScope()
    {
        QFETCH(QString, node); QFETCH(QString, stage); QFETCH(QString, scope);
        QFETCH(bool, revised);
        Fixture fixture;
        if (revised) fixture.candidateStatus = "ready";
        if (node == "repair_1") fixture.reviewDetails.append(reviewDetail("src/worker.cpp", "before", "fixed"));
        fixture.setPhase("succeeded", "");
        Ui ui(fixture); QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId); QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage(stage)); QVERIFY(ui.chooseNode(node));
        const bool historical = stage == "delivery" && scope == "node";
        QVERIFY(ui.click(historical ? "workflowHistoricalDeliveryChanges" : "workflowNodeOpenChanges"));
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "new"));
        QVERIFY(showsText(ui.find("changeReaderScope"), historical ? "历史交付" : scope == "task" ? "任务累计" : "本轮"));
        const auto detail = std::find_if(fixture.source.requests.crbegin(), fixture.source.requests.crend(),
            [](const Request &r) { return r.path.contains("/changes/file?"); });
        QVERIFY(detail != fixture.source.requests.crend());
        const QUrlQuery query(QUrl::fromEncoded(detail->path));
        QCOMPARE(query.queryItemValue("scope"), scope);
        if (scope == "node") {
            QCOMPARE(query.queryItemValue("node_id"), node);
            QCOMPARE(query.queryItemValue("attempt"), QString("1"));
        }
        if (node == "repair_1") {
            QVERIFY(ui.click(ui.find("changeReaderFile", "path", "src/worker.cpp")));
            QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "fixed"));
            QVERIFY(ui.click("changeReaderCurrentTask"));
            QTRY_VERIFY(showsText(ui.find("changeReaderScope"), "任务累计"));
            QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "fixed"));
            QCOMPARE(ui.missions.changeReview()->path(), "src/worker.cpp");
        }
        QVERIFY(ui.click("changeReaderBack"));
        QCOMPARE(ui.find("workflowPage")->property("selectedNodeId").toString(), node);
        QVERIFY(ui.find("workflowDetails")->isVisible());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void pinnedReaderUpdatesWhenNodePublishesAnotherAttempt()
    {
        Fixture fixture;
        const QString path = "src/window.cpp";
        auto staleDetail = reviewDetail(path, "old", "superseded body");
        fixture.reviewDetails = {staleDetail};
        staleDetail["comparison_id"] = fixture.reviewVersion;
        Request staleRead, nextIndex;
        fixture.intercept = [&](const Request &r) {
            if (r.path.contains("/changes/file?")) {
                staleRead = r;
                return true;
            }
            if (!staleRead.path.isEmpty() && r.path.contains("/changes?") && r.path.contains("scope=node")) {
                nextIndex = r;
                return true;
            }
            return false;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId); QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage("implementation")); QVERIFY(ui.chooseNode("implementer"));
        QVERIFY(ui.click("workflowNodeOpenChanges"));
        QTRY_VERIFY(ui.find("workflowCodeChangeReader"));
        QTRY_VERIFY(!staleRead.path.isEmpty());
        QTRY_VERIFY(!fixture.streams.isEmpty() && fixture.streams.last().socket);
        const auto notifyWrite = [&](const QJsonObject &detail) {
            fixture.sendEvent("workspace.file_changed", "implementer", {{"path", detail.value("path")},
                {"attempt", 1}, {"after_sha256", detail.value("after").toObject().value("sha256")}});
        };
        QStringList tail;
        for (int i = 1; i <= 100; ++i) tail.append(QString("unchanged line %1").arg(i));
        const auto body = [&](const QString &first) { return first + '\n' + tail.join('\n'); };
        fixture.setPhase("running", "implementer", 9);
        fixture.reviewDetails = {reviewDetail(path, body("old"), body("first write"))};
        fixture.reviewVersion = QString(64, 'c');
        notifyWrite(fixture.reviewDetails.first().toObject());
        QTRY_VERIFY(!nextIndex.path.isEmpty());
        // The superseded detail arrives after the SSE invalidation, while the
        // server still holds the newer index. It must never populate the rows.
        Source::json(staleRead, staleDetail);
        QTest::qWait(50);
        QCOMPARE(ui.missions.changeReview()->rows()->count(), 0);
        fixture.intercept = {};
        fixture.serveReview(nextIndex);
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "first write"));

        fixture.setPhase("running", "implementer", 10);
        fixture.reviewDetails = {reviewDetail(path, body("old"), body("latest write"))};
        fixture.reviewVersion = QString(64, 'd');
        bool conflict = false;
        fixture.intercept = [&](const Request &request) {
            if (conflict || !request.path.contains("/changes/file?")) return false;
            conflict = true;
            // The comparison changed between reading the index and requesting the detail.
            fixture.reviewVersion = QString(64, 'e');
            Source::json(request, {{"error", QJsonObject{{"code", "comparison_changed"}, {"message", "Reload the index"},
                {"task_id", MissionId}, {"details", QJsonArray{}}}}}, 409);
            return true;
        };
        notifyWrite(fixture.reviewDetails.first().toObject());
        QTRY_VERIFY(conflict);
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "latest write"));
        // Finish the preceding revision and its deferred scroll-to-first-change
        // before measuring the independent write to the other file.
        QTRY_VERIFY(ui.missions.synchronized() && ui.missions.revision() == 10);
        QCoreApplication::processEvents();

        auto *rows = ui.find("changeReaderRows"); QVERIFY(rows);
        QVERIFY(rows->setProperty("contentY", 700.0));
        QTRY_COMPARE(rows->property("contentY").toReal(), 700.0);
        auto *selected = ui.find("changeReaderFile", "path", path);
        QVERIFY(selected);
        selected->forceActiveFocus(Qt::TabFocusReason);
        QPointer<QQuickItem> focused = ui.window->activeFocusItem();
        QCOMPARE(focused.data(), selected);
        const auto requestStart = fixture.source.requests.size();
        const auto added = reviewDetail("src/added.cpp", {}, "new file");
        fixture.reviewDetails.prepend(added);
        fixture.reviewVersion = QString(64, 'f');
        fixture.setPhase("running", "implementer", 11);
        notifyWrite(added);
        QTRY_VERIFY(ui.find("changeReaderFile", "path", "src/added.cpp"));
        QTRY_VERIFY(ui.missions.synchronized() && ui.missions.revision() == 11);
        QCOMPARE(ui.missions.changeReview()->path(), path);
        QCOMPARE(rows->property("contentY").toReal(), 700.0);
        QVERIFY(focused);
        QCOMPARE(ui.window->activeFocusItem(), focused.data());
        QCOMPARE(focused->property("path").toString(), path);
        QVERIFY(!ui.missions.changeReview()->loading());
        for (const auto &request : fixture.source.requests.sliced(requestStart)) {
            QVERIFY(!request.path.contains("/changes/file?"));
            QVERIFY(!request.path.endsWith("/artifacts"));
        }

        // After rollback the first attempt is still queryable in history, but
        // the pinned writer has no current changes until it starts again.
        fixture.setPhase("running", "implementer", 12);
        for (int i = 0; i < fixture.nodes.size(); ++i) {
            auto node = fixture.nodes[i].toObject();
            if (node.value("node_id") == "implementer") {
                node["status"] = "ready";
                node["result"] = QJsonValue::Null;
                fixture.nodes[i] = node;
            }
        }
        ui.missions.refresh();
        QTRY_COMPARE(ui.missions.revision(), 12);
        QTRY_COMPARE(ui.missions.changeReview()->attempt(), 0);
        QTRY_COMPARE(rows->property("count").toInt(), 0);
        QVERIFY(ui.missions.changeReview()->files().isEmpty());
        QVERIFY(showsText(ui.find("changeReaderScope"), "等待下一次尝试"));

        auto artifacts = fixture.artifacts.value("items").toArray();
        const QString replacementId = "10000000-0000-4000-a000-000000000036";
        for (const auto &value : fixture.artifacts.value("items").toArray()) {
            auto replacement = value.toObject();
            if (replacement.value("artifact_type") != "ChangeSet") continue;
            replacement["artifact_id"] = replacementId;
            auto content = replacement.value("content").toObject();
            auto files = content.value("files").toArray();
            auto file = files.first().toObject(); file["unified_diff"] = "+ corrected next attempt\n";
            files[0] = file; content["files"] = files; replacement["content"] = content;
            replacement["content_sha256"] = QString::fromLatin1(QCryptographicHash::hash(
                QJsonDocument(content).toJson(QJsonDocument::Compact), QCryptographicHash::Sha256).toHex());
            artifacts.append(replacement);
        }
        fixture.artifacts["items"] = artifacts;
        fixture.setOutputs("implementer", QJsonArray{replacementId});
        fixture.reviewDetails = {reviewDetail("src/window.cpp", "old", "corrected next attempt")};
        fixture.reviewVersion = QString(64, 'b');
        fixture.setPhase("running", "validation_1", 13);
        for (int i = 0; i < fixture.nodes.size(); ++i) {
            auto node = fixture.nodes[i].toObject();
            if (node.value("node_id") == "implementer") {
                node["attempt"] = 2;
                fixture.nodes[i] = node;
            }
        }
        ui.missions.refresh();
        QTRY_COMPARE(ui.missions.revision(), 13); QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "corrected next attempt"));
        const auto detail = std::find_if(fixture.source.requests.crbegin(), fixture.source.requests.crend(),
            [](const Request &r) { return r.path.contains("/changes/file?"); });
        QVERIFY(detail != fixture.source.requests.crend());
        QCOMPARE(QUrlQuery(QUrl::fromEncoded(detail->path)).queryItemValue("attempt"), QString("2"));
        QVERIFY(ui.click("changeReaderBack"));
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QCOMPARE(page->property("selectedNodeId").toString(), QString("implementer"));
        QVERIFY(page->property("selectionPinned").toBool());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void liveReviewReconcilesMissedRepairWriteOnReconnect()
    {
        Fixture fixture;
        fixture.setPhase("running", "repair_1");
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized() && !fixture.streams.isEmpty());
        auto *review = ui.missions.changeReview();
        review->open("", 0);
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "new"));
        const auto path = review->path();
        const auto artifactReads = [&] {
            return std::count_if(fixture.source.requests.cbegin(), fixture.source.requests.cend(),
                [](const Request &r) { return r.path.endsWith("/artifacts"); });
        };
        const auto initialReads = artifactReads();
        auto *keep = ui.find("changeReaderKeepAll");
        QVERIFY(keep && keep->isEnabled());
        QVERIFY(!ui.find("changeReaderUndoFile")->isEnabled());
        QVERIFY(QMetaObject::invokeMethod(keep, "pressed"));
        Request delayedKeep;
        QJsonObject receipt;
        fixture.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/changes/decision")) return false;
            delayedKeep = r;
            return true;
        };
        for (int revision : {9, 10}) {
            const auto requestStart = fixture.source.requests.size();
            fixture.setPhase("running", "repair_1", revision);
            const auto text = QString("repair version %1").arg(revision);
            const auto detail = reviewDetail(path, "old", text);
            fixture.reviewDetails = {detail};
            fixture.reviewVersion = detail.value("after").toObject().value("sha256").toString();
            fixture.sendEvent("workspace.file_changed", "repair_1",
                {{"path", path}, {"after_sha256", fixture.reviewVersion}, {"attempt", 1}});
            QTRY_VERIFY(ui.find("changeReaderNewCell", "code", text));
            if (revision == 9) {
                QVERIFY(QMetaObject::invokeMethod(keep, "clicked"));
                QVERIFY(!review->decisionError().isEmpty());
                QVERIFY(!review->submitting());
            }
            QTRY_COMPARE(ui.missions.revision(), revision);
            const auto requests = fixture.source.requests.sliced(requestStart);
            QCOMPARE(std::count_if(requests.cbegin(), requests.cend(),
                [](const Request &r) { return r.path.contains("/changes?"); }), 1);
            if (revision == 9) {
                QVERIFY(ui.click("changeReaderKeepFile"));
                QTRY_VERIFY(delayedKeep.socket);
                auto file = QJsonObject::fromVariantMap(review->files().first().toMap());
                file["kept"] = true;
                receipt = taskChanges(MissionId);
                receipt["files"] = QJsonArray{file};
                receipt["comparison_id"] = fixture.reviewVersion;
                receipt["candidate_id"] = fixture.reviewVersion;
            }
        }
        Source::json(delayedKeep, receipt);
        QTRY_VERIFY(!review->submitting());
        QVERIFY(!review->selectedKept());
        QVERIFY(ui.find("changeReaderNewCell", "code", "repair version 10"));
        QCOMPARE(artifactReads(), initialReads);
        fixture.streams.last().socket->disconnectFromHost();
        QTRY_COMPARE(ui.missions.connectionState(), "recovering");
        fixture.setPhase("running", "repair_1", 11);
        fixture.reviewVersion = QString(64, 'f');
        fixture.reviewDetails = {reviewDetail("src/another.cpp", {}, "created offline"),
            reviewDetail(path, "old", "written while disconnected")};
        QTRY_COMPARE_WITH_TIMEOUT(fixture.streams.size(), 2, 5000);
        QVERIFY(fixture.streams.last().headers.toLower().contains("last-event-id: " + MissionId.toUtf8() + ":11"));
        QTRY_COMPARE(review->taskChangeCount(), 2);
        QTRY_VERIFY(ui.find("changeReaderNewCell", "code", "written while disconnected"));
        QCOMPARE(review->path(), path);
    }
    void completedStagesCanExpandAndCollapse()
    {
        Fixture fixture; fixture.setPhase("succeeded", ""); Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QQuickItem *stage = nullptr, *expand = nullptr;
        QTRY_VERIFY((stage = ui.find("workflowStage", "stageId", "analysis")));
        QTRY_VERIFY((expand = ui.find("workflowStageExpand", "stageId", "analysis")));
        const bool initiallyExpanded = stage->property("expanded").toBool();
        QVERIFY(ui.click(expand));
        QTRY_COMPARE(stage->property("expanded").toBool(), !initiallyExpanded);
        QVERIFY(ui.click(expand));
        QTRY_COMPARE(stage->property("expanded").toBool(), initiallyExpanded);
        QVERIFY(ui.expandStage("analysis"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "root_cause_analysis"));
        QVERIFY(ui.find("workflowNode", "nodeId", "root_cause_analysis")->isVisible());
        QVERIFY(ui.chooseNode("root_cause_analysis"));
        QCOMPARE(ui.find("workflowPage")->property("selectedNodeId").toString(), QString("root_cause_analysis"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void futureArtifactAlongsideValidationKeepsMissionDetailsReadable()
    {
        Fixture fixture;
        const QString futureId = "10000000-0000-4000-a000-000000000023";
        const QString futureType = "FutureDiagnostics";
        const QString opaqueText = "Future-only diagnostic payload";
        QJsonObject content{{"summary", opaqueText}};
        auto items = fixture.artifacts.value("items").toArray();
        items.append(QJsonObject{{"artifact_id", futureId}, {"artifact_type", futureType},
            {"schema_version", "1.0"}, {"task_id", MissionId}, {"producer", "orchestrator.v1"},
            {"producer_node", "validation_0"}, {"created_at", "2026-10-27T08:01:00Z"},
            {"parent_artifact_ids", QJsonArray{Validation0}}, {"content", content},
            {"content_sha256", QString::fromLatin1(QCryptographicHash::hash(
                QJsonDocument(content).toJson(QJsonDocument::Compact), QCryptographicHash::Sha256).toHex())}});
        fixture.artifacts["items"] = items;
        fixture.setOutputs("validation_0", QJsonArray{Validation0, futureId});
        fixture.setPhase("succeeded", "");
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QCOMPARE(ui.missions.validation()->reports().size(), 1);
        QCOMPARE(ui.missions.validation()->status(), QString("passed"));
        QCOMPARE(ui.missions.diff()->patch(), QString("@@ -1 +1 @@\n-old\n+new"));

        QVERIFY(ui.expandStage("plan"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "generate_plan"));
        QVERIFY(ui.chooseNode("generate_plan"));
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), "Cancel, then verify."));

        QVERIFY(ui.expandStage("verification"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "validation_0"));
        QVERIFY(ui.chooseNode("validation_0"));
        QQuickItem *report = nullptr;
        QTRY_VERIFY((report = ui.find("workflowArtifactPanel", "kind", "ValidationReport")));
        QVERIFY(showsText(report, "Validation passed."));
        QVERIFY(showsText(report, "All passed."));
        auto *future = ui.find("workflowArtifactPanel", "kind", futureType);
        QVERIFY(showsText(future, futureType));
        QVERIFY(showsText(future, "当前客户端暂不支持详情"));
        QVERIFY(!showsText(future, opaqueText));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void validationArtifactsStayWithTheirOwnRound()
    {
        Fixture fixture; fixture.addSecondValidation(); fixture.setPhase("succeeded", ""); Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(ui.find("workflowStage", "stageId", "verification"));
        QVERIFY(ui.expandStage("verification"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "validation_0"));
        QVERIFY(ui.chooseNode("validation_0"));
        QTRY_COMPARE(ui.visibleArtifactIds(), QStringList{Validation0});
        QVERIFY(ui.chooseNode("validation_1"));
        QTRY_COMPARE(ui.visibleArtifactIds(), QStringList{Validation1});
        QVERIFY(ui.chooseNode("validation_0"));
        QTRY_COMPARE(ui.visibleArtifactIds(), QStringList{Validation0});
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void repairRoutingShowsTheOutcomeWithoutChangingBackendState()
    {
        Fixture fixture;
        fixture.setPhase("running", "repair_1");
        fixture.setOutputs("validation_0", QJsonArray{Validation0}, "repair");
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage("verification"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "validation_0"));
        QVERIFY(ui.chooseNode("validation_0"));
        QTRY_VERIFY(ui.find("workflowDetails"));
        QTRY_COMPARE(ui.find("workflowDetails")->property("status").toString(), QString("needs_repair"));
        bool checkedValidationNode = false;
        for (int i = 0; i < ui.missions.graph()->count(); ++i) {
            const auto node = ui.missions.graph()->get(i);
            if (node.value("nodeId").toString() != "validation_0") continue;
            QCOMPARE(node.value("status").toString(), QString("succeeded"));
            QCOMPARE(node.value("result").toMap().value("next_route").toString(), QString("repair"));
            checkedValidationNode = true;
        }
        QVERIFY(checkedValidationNode);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void approvalUsesTheCurrentFrozenControllerPackage()
    {
        Fixture fixture; fixture.setPhase("awaiting_human", "execution_approval"); Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QTRY_COMPARE(page->property("selectedNodeId").toString(), QString("execution_approval"));
        QVERIFY(ui.click("workflowAttentionButton"));
        QTRY_VERIFY(ui.find("missionApproveButton"));
        auto *approve = ui.find("missionApproveButton");
        QTRY_VERIFY(approve->isEnabled());
        const auto frozen = fixture.mission.value("review").toObject();
        QVERIFY(ui.click(approve));
        QTRY_COMPARE(fixture.approvals.size(), 1);
        const auto body = fixture.approvals.first();
        QCOMPARE(body.value("expected_revision").toInteger(), 8);
        QCOMPARE(body.value("decision").toString(), QString("approved"));
        QCOMPARE(body.value("task_spec_hash"), frozen.value("task_spec_hash"));
        QCOMPARE(body.value("plan_hash"), frozen.value("plan_hash"));
        QCOMPARE(body.value("scope_hash"), frozen.value("scope_hash"));
        QTRY_COMPARE(ui.missions.status(), QString("running"));
        ui.missions.approval()->approve();
        QTest::qWait(30);
        QCOMPARE(fixture.approvals.size(), 1);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void buildRepairFromFailedBaseline_data()
    {
        QTest::addColumn<bool>("approve");
        QTest::addColumn<QString>("source");
        QTest::newRow("approve-verify-continue") << true << McpId;
        QTest::newRow("reject-independent-inventory") << false << QString("independent_acceptance");
        QTest::newRow("no-trusted-inventory") << false << QString{};
    }
    void buildRepairFromFailedBaseline()
    {
        QFETCH(bool, approve);
        QFETCH(QString, source);
        Fixture fixture;
        fixture.setPhase("retryable", "baseline_capture");
        for (auto entry : fixture.nodes) {
            auto node = entry.toObject();
            if (node.value("node_id") == "baseline_capture") { node["status"] = "retryable"; entry = node; }
        }
        const QString plan(64, 'a'), scope(64, 'b');
        QJsonObject command{{"phase","cmake_configure"},{"cwd","D:/project/client"},{"executed",true},
            {"shell",false},{"executable","cmake"},{"args",QJsonArray{"-S","client","-B","out"}},
            {"exit_code",1},{"output_summary","CMake Error at CMakeLists.txt:9: Parse error"},
            {"stdout","generator diagnostic"},{"stderr","complete parser diagnostic"},{"log_artifact_id", Validation0}};
        QJsonObject protectionRecord{{"inventory_status","unavailable"},{"static_names",QJsonArray{"public"}},
            {"trusted_source", source.isEmpty() ? QJsonValue::Null : QJsonValue(source)},
            {"trusted_names", source.isEmpty() ? QJsonArray{} : QJsonArray{"public","dynamic"}}};
        if (!source.isEmpty()) protectionRecord["reference_sha256"] = QString(64,'e');
        QJsonObject evidence{{"summary","CMakeLists.txt:9: Parse error"},{"command",command},
            {"phase","cmake_configure"},{"cmake_source_dir","client"},{"toolchain_profile","cmake-ctest-v1"},
            {"test_protection", protectionRecord},{"relevant_file_hashes",QJsonObject{{"client/CMakeLists.txt",QString(64,'c')}}}};
        QJsonObject record{{"task_id",MissionId},{"status","available"},{"revision",8},{"evidence",evidence},
            {"allowed_files",QJsonArray{}},{"validation_steps",QJsonArray{}},{"plan_hash",QJsonValue::Null},
            {"scope_hash",QJsonValue::Null},{"result",QJsonValue::Null},{"continued_task_id",QJsonValue::Null},{"patch",""}};
        QList<QJsonObject> requests;
        fixture.intercept = [&](const Request &request) {
            if (!request.path.endsWith("/build-repair")) return false;
            if (request.method == "POST") {
                requests.append(request.body);
                const auto action = request.body.value("action");
                record["revision"] = record.value("revision").toInteger() + 1;
                if (action == "propose") {
                    record["status"] = "pending"; record["plan_hash"] = plan; record["scope_hash"] = scope;
                    record["allowed_files"] = QJsonArray{"client/CMakeLists.txt"};
                    record["validation_steps"] = QJsonArray{"configure", "build", "ctest_inventory", "ctest"};
                    record["patch"] = "--- a/client/CMakeLists.txt\n+++ b/client/CMakeLists.txt\n@@ -9 +9 @@\n-project(client))\n+project(client)\n";
                } else if (action == "continue") {
                    record["status"] = "continued"; record["continued_task_id"] = Validation1;
                } else record["status"] = action == "approve" ? "running" : "rejected";
            } else if (record.value("status") == "running") {
                record["status"] = "verified";
                record["revision"] = record.value("revision").toInteger() + 1;
                record["result"] = verifiedBuildRepair(plan);
            }
            Source::json(request, record);
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(ui.find("workflowAttentionButton") && ui.find("workflowAttentionButton")->isVisible()
                    && ui.find("workflowAttentionButton")->isEnabled());
        QVERIFY(ui.click("workflowAttentionButton"));
        QTRY_VERIFY(ui.find("buildRepair_propose") && ui.find("buildRepair_propose")->isVisible());
        QVERIFY(ui.find("workflowBuildFailureEvidence")->property("value").toString().contains("CMakeLists.txt:9"));
        QVERIFY(ui.find("workflowBuildFailureCommand")->property("text").toString().contains(Validation0));
        QVERIFY(ui.find("workflowBuildFailureCommand")->property("text").toString().contains("complete parser diagnostic"));
        auto protection = ui.find("workflowBuildRepairTestProtection")->property("value").toString();
        QVERIFY(protection.contains("修前 CTest 清单不可取得") && protection.contains("静态登记：1"));
        if (source == McpId) QVERIFY(protection.contains("可信历史任务：" + McpId));
        else if (source == "independent_acceptance") QVERIFY(protection.contains("独立验收清单（2 项测试）"));
        else QVERIFY(protection.contains("缺少可信的修前清单依据"));
        QCOMPARE(protection.contains(QString(64,'e')), !source.isEmpty());
        QVERIFY(ui.click("buildRepair_propose"));
        QTRY_COMPARE(requests.size(), 1);
        QCOMPARE(requests.first(), (QJsonObject{{"action","propose"},{"expected_revision",8}}));
        auto *card = ui.find("workflowBuildRepairApproval");
        QTRY_VERIFY(card && card->isVisible());
        QVERIFY(card->property("value").toString().contains("client/CMakeLists.txt"));
        QVERIFY(card->property("value").toString().contains("ctest_inventory"));
        const auto action = approve ? "approve" : "reject";
        QVERIFY(ui.click(QString("buildRepair_") + action));
        QTRY_COMPARE(requests.size(), 2);
        QCOMPARE(requests.last(), (QJsonObject{{"action",action},{"expected_revision",9},{"plan_hash",plan},{"scope_hash",scope}}));
        if (approve) {
            QTRY_VERIFY(ui.find("buildRepair_continue")->isVisible());
            const auto verification = ui.find("workflowBuildRepairVerification")->property("value").toString();
            QVERIFY(verification.contains("Ninja") && verification.contains("unit") && verification.contains("CTest 通过 2 项"));
            QVERIFY(ui.click("buildRepair_continue"));
            QTRY_COMPARE(requests.size(), 3);
            QCOMPARE(requests.last(), (QJsonObject{{"action","continue"},{"expected_revision",11},{"plan_hash",plan},{"scope_hash",scope}}));
            QTRY_COMPARE(ui.missions.taskId(), Validation1);
        } else {
            QTRY_COMPARE(ui.missions.buildRepair()->record().value("status").toString(), QString("rejected"));
            QVERIFY(!ui.find("buildRepair_approve")->isVisible());
            QVERIFY(!ui.find("buildRepair_continue")->isVisible());
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void malformedBuildRepairCannotAuthorizeAnAction_data()
    {
        QTest::addColumn<QJsonObject>("record");
        const QString plan(64,'a'), file("CMakeLists.txt");
        const QJsonObject hashes{{file,QString(64,'e')}};
        QJsonObject evidence{{"phase","preset_resolution"},{"summary","Invalid project preset"},{"cmake_source_dir","."},
            {"toolchain_profile","cmake-ctest-v1"},{"relevant_file_hashes",hashes},
            {"command",QJsonObject{{"executed",false},{"output_summary","parse error"}}}};
        QJsonObject record{{"task_id",MissionId},{"revision",8},{"status","pending"},{"evidence",evidence},
            {"allowed_files",QJsonArray{file}},{"validation_steps",QJsonArray{"configure","build","inventory","ctest"}},
            {"plan_hash",plan},{"scope_hash",QString(64,'b')},{"result",QJsonValue::Null},{"continued_task_id",QJsonValue::Null}};
        record["patch"] = " \n ";
        QTest::newRow("empty-patch") << record;
        record["patch"] = "--- a/CMakeLists.txt\n+++ b/CMakeLists.txt\n@@ -1 +1 @@\n-project(app))\n+project(app)\n";
        evidence["relevant_file_hashes"] = QJsonObject{{"other.cmake",QString(64,'e')}}; record["evidence"] = evidence;
        QTest::newRow("unbound-preimage") << record;
        evidence["relevant_file_hashes"] = QJsonObject{{file,"invalid"}}; record["evidence"] = evidence;
        QTest::newRow("invalid-preimage") << record;
        evidence["relevant_file_hashes"] = hashes; record["evidence"] = evidence;
        record["status"] = "verified";
        const auto valid = verifiedBuildRepair(plan);
        const auto add = [&](const char *name, const QString &key, const QJsonValue &value) {
            auto result = valid; result[key] = value; record["result"] = result;
            QTest::newRow(name) << record;
        };
        add("invalid-head","head_commit","HEAD");
        add("invalid-patch-hash","patch_sha256","invalid");
        add("different-approved-plan","approved_plan_hash",QString(64,'1'));
        auto commands = valid.value("commands").toArray();
        commands.removeFirst();
        add("missing-configure","commands",commands);
        const auto commandError = [&](const char *name, const QString &key, const QJsonValue &value) {
            auto runs = valid.value("commands").toArray();
            auto test = runs.last().toObject(); test[key] = value; runs[runs.size() - 1] = test;
            add(name,"commands",runs);
        };
        commandError("wrong-phase","phase","ctest_inventory");
        commandError("not-executed","executed",false);
        commandError("nonzero-exit","exit_code",1);
        commandError("missing-log","log_artifact_id",QJsonValue::Null);
        auto tests = valid.value("tests").toObject();
        tests["passed"] = 0; add("no-passing-tests","tests",tests);
        tests["passed"] = 1; add("test-count-mismatch","tests",tests);
        record["status"] = "continued"; record["continued_task_id"] = McpId;
        tests["passed"] = 2; tests["skipped"] = 1; add("continued-with-skipped-test","tests",tests);
    }
    void malformedBuildRepairCannotAuthorizeAnAction()
    {
        QFETCH(QJsonObject, record);
        Source source;
        source.handle = [&](const Request &request) { Source::json(request, record); };
        BuildRepairClient client;
        client.setContext(source.url(), MissionId);
        client.refresh();
        QTRY_VERIFY(!client.busy());
        QVERIFY(client.record().isEmpty());
        QVERIFY(!client.error().isEmpty());
        client.act(record.value("status") == "pending" ? "approve" : "continue", record.toVariantMap());
        QVERIFY(!client.busy());
        QCOMPARE(source.requests.size(), 1);
        QCOMPARE(source.requests.first().method, "GET");
    }
    void scopePanelFollowsExplicitActionOnCustomNode_data()
    {
        QTest::addColumn<bool>("selection");
        QTest::newRow("plan") << false;
        QTest::newRow("selection") << true;
    }
    void scopePanelFollowsExplicitActionOnCustomNode()
    {
        QFETCH(bool, selection);
        Fixture fixture;
        const QString writer = selection ? "candidate_1_implementer" : "apply_changes";
        if (selection) fixture.candidateStatus = "awaiting_scope";
        else {
            fixture.nodes.append(QJsonObject{{"node_id", writer}, {"node_type", "agent"},
                {"pending_action", "scope_expansion"}, {"result", QJsonValue::Null}});
            fixture.definitions.append(QJsonObject{{"node_id", writer}, {"node_type", "agent"},
                {"handler", "apply_patch"}, {"dependencies", QJsonArray{}}, {"agent_id", "writer.v1"},
                {"agent_definition_hash", QJsonValue::Null}, {"settings", QJsonObject{}}});
        }
        auto proposal = fixtureJson("protocol/examples.json").value("mission_scope_expansion_preview").toObject();
        proposal["task_id"] = MissionId; proposal["node_id"] = writer;
        auto items = fixture.artifacts.value("items").toArray();
        QJsonObject spec, plan;
        for (const auto &item : items) {
            const auto artifact = item.toObject();
            if (artifact.value("artifact_type") == "TaskSpec") spec = artifact;
            if (artifact.value("artifact_type") == "ExecutionPlan") plan = artifact;
        }
        const auto oldSpec = spec.value("artifact_id"), oldPlan = plan.value("artifact_id");
        spec["artifact_id"] = proposal.value("task_spec_artifact_id");
        spec["parent_artifact_ids"] = QJsonArray{oldSpec};
        spec["content_sha256"] = proposal.value("task_spec_hash");
        plan["artifact_id"] = proposal.value("plan_artifact_id");
        plan["parent_artifact_ids"] = QJsonArray{spec.value("artifact_id"), oldPlan};
        plan["content_sha256"] = proposal.value("plan_hash");
        auto content = plan.value("content").toObject();
        content["task_spec_artifact_id"] = spec.value("artifact_id");
        plan["content"] = content;
        items.append(spec); items.append(plan);
        fixture.artifacts["items"] = items;
        fixture.setPhase(selection ? "succeeded" : "awaiting_human", writer, proposal.value("revision").toInteger());
        fixture.intercept = [&](const Request &r) {
            if (selection && r.path.endsWith("/approvals")) {
                fixture.approvals.append(r.body);
                fixture.candidateStatus = "editing";
                Source::json(r, fixture.mission, 202);
                return true;
            }
            if (!r.path.endsWith("/scope-expansion")) return false;
            Source::json(r, proposal);
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.approval()->scopeAvailable());
        if (selection) {
            QVERIFY(ui.click("workflowOpenChanges"));
            QTRY_VERIFY(ui.find("changeReaderScopeRequest") && ui.find("changeReaderScopeRequest")->isEnabled());
            QVERIFY(ui.click("changeReaderScopeRequest"));
        } else QVERIFY(ui.click("workflowAttentionButton"));
        QTRY_VERIFY(ui.find("workflowScopePanel", "visible", "true"));
        auto *approve = ui.find("workflowScopeApprove", "visible", "true");
        QVERIFY(approve && approve->isEnabled());
        QSignalSpy accepted(ui.missions.approval(), &ApprovalController::scopeExpansionApproved);
        QVERIFY(ui.click(approve));
        QTRY_COMPARE(fixture.approvals.size(), 1);
        const auto decision = fixture.approvals.first();
        QCOMPARE(decision.value("decision").toString(), "approved");
        QCOMPARE(decision.value("approval_type").toString(), "scope_expansion");
        QCOMPARE(decision.value("expected_revision"), proposal.value("revision"));
        for (const auto key : {"task_spec_hash", "plan_hash", "scope_hash"})
            QCOMPARE(decision.value(key), proposal.value(key));
        QTRY_COMPARE(accepted.size(), 1);
        if (selection) QTRY_COMPARE(ui.missions.changeReview()->candidateStatus(), QString("editing"));
        else QTRY_COMPARE(ui.missions.status(), QString("running"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void missionSkillsFromMain()
    {
        const QString url = qEnvironmentVariable("FORGEPILOT_SKILLS_URL");
        if (url.isEmpty()) QSKIP("Run client/tests/run_mission_skills_integration.py for the local backend");
        const QString phase = qEnvironmentVariable("FORGEPILOT_SKILLS_PHASE");
        Ui ui{QUrl(url)};
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        if (phase == "publish") {
            const auto source = qEnvironmentVariable("FORGEPILOT_SKILLS_SOURCE_ID");
            QTRY_VERIFY(ui.find("missionTaskRow", "taskId", source));
            QVERIFY(ui.click(ui.find("missionTaskRow", "taskId", source)));
            QTRY_VERIFY(ui.missions.synchronized() && ui.missions.snapshot().value("status") == "cancelled");
            QVERIFY(ui.click("workflowExtractSkillButton"));
            auto fill = [&](const QString &field, const QString &value) {
                auto *input = ui.find(field);
                if (!ui.click(input)) return false;
                QTest::keyClick(ui.window, Qt::Key_A, Qt::ControlModifier);
                for (const QChar ch : value) QTest::keyClick(ui.window, ch.toLatin1());
                return input->property("text").toString() == value;
            };
            QTRY_VERIFY(ui.find("skillDraftNote") && ui.find("skillDraftNote")->isVisible());
            QVERIFY(fill("skillDraftNote", "Checked at cancellation."));
            QTRY_VERIFY(ui.find("skillDraftCreateManual") && ui.find("skillDraftCreateManual")->isEnabled());
            QVERIFY(ui.click("skillDraftCreateManual"));
            QTRY_VERIFY(ui.find("skillDraftName") && ui.find("skillDraftName")->isVisible());
            // Locate a specific JSON pointer in the immutable TaskSpec. The
            // runner reads the expected ID and value independently over HTTP.
            const auto locator = qEnvironmentVariable("FORGEPILOT_SKILLS_SOURCE_ARTIFACT") + "/objective";
            auto *pointer = ui.find("skillDraftEvidence", "text", QStringLiteral("来源记录 · ") + locator);
            QVERIFY(ui.click(pointer));
            QTRY_VERIFY(ui.find("skillDraftSourceRecord") && ui.find("skillDraftSourceRecord")->isVisible());
            QCOMPARE(ui.find("skillDraftSourceRecord")->property("text").toString(),
                source + "\n\n" + locator + "\n\n" + qEnvironmentVariable("FORGEPILOT_SKILLS_SOURCE_VALUE"));
            QTest::keyClick(ui.window, Qt::Key_Escape);
            QTRY_VERIFY(!ui.find("skillDraftSourceRecord") || !ui.find("skillDraftSourceRecord")->isVisible());
            QTest::keyClick(ui.window, Qt::Key_Escape);
            QTRY_VERIFY(!ui.find("skillDraftName") || !ui.find("skillDraftName")->isVisible());
            QVERIFY(ui.click("workflowExtractSkillButton"));
            QTRY_VERIFY(ui.find("skillDraftListItem") && ui.find("skillDraftListItem")->isEnabled());
            QVERIFY(ui.click("skillDraftListItem"));
            QTRY_VERIFY(ui.find("skillDraftObservation") && ui.find("skillDraftObservation")->isVisible());
            QCOMPARE(ui.find("skillDraftObservation")->property("text").toString(), QString("Checked at cancellation."));
            QVERIFY(fill("skillDraftName", "Clamp investigation"));
            QVERIFY(fill("skillDraftTriggers", "negative inputs"));
            QVERIFY(fill("skillDraftBody", "Check the value before clamping."));
            QVERIFY(fill("skillDraftBoundaries", "Only signed input validation."));
            for (const auto *name : {"skillDraftRootStage", "skillDraftImpactStage"}) {
                auto *stage = ui.find(name);
                QVERIFY(stage);
                if (!stage->property("checked").toBool()) QVERIFY(ui.click(stage));
                QVERIFY(stage->property("checked").toBool());
            }
            QVERIFY(ui.click("skillDraftSave"));
            QTRY_VERIFY(ui.find("skillDraftPublish") && ui.find("skillDraftPublish")->isEnabled());
            QVERIFY(ui.click("skillDraftPublish"));
            QTRY_VERIFY(ui.find("skillDraftPublishedVersion") && ui.find("skillDraftPublishedVersion")->isVisible());
        } else {
            QVERIFY(phase == "selected" || phase == "zero");
            const bool selected = phase == "selected";
            ui.find("missionRequestInput")->setProperty("text", "Clamp negative inputs");
            ui.find("missionRepositoryInput")->setProperty("text", qEnvironmentVariable("FORGEPILOT_SKILLS_REPO"));
            ui.find("missionTaskType")->setProperty("currentIndex", 1);
            QTRY_VERIFY(ui.find("missionSkillChoice") && ui.find("missionSkillChoice")->isVisible());
            QVERIFY(!ui.find("missionSkillChoice")->property("checked").toBool());
            QVERIFY(ui.click("missionPreviewButton"));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.creationReady(), 20000);
            QTRY_VERIFY(ui.find("missionSkillChoice") && ui.find("missionSkillChoice")->isEnabled());
            auto *choice = ui.find("missionSkillChoice");
            QVERIFY(choice->property("text").toString().contains("Clamp investigation"));
            QVERIFY(!choice->property("checked").toBool());
            if (selected) {
                QVERIFY(ui.click(choice));
                QVERIFY(choice->property("checked").toBool());
            }
            QVERIFY(ui.click("missionCreateButton"));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.approval()->available() && ui.missions.synchronized(), 30000);
            QVERIFY(ui.click("workflowSkillHistoryButton"));
            auto *history = ui.find("missionSkillHistoryText");
            QVERIFY(history);
            QTRY_VERIFY(history->property("text").toString().contains(selected
                ? QStringLiteral("已提供给模型 · 分析问题根因") : QStringLiteral("创建此任务时未选择技能")));
            if (selected) {
                QVERIFY(history->property("text").toString().contains(QStringLiteral("已提供给模型 · 分析影响与测试")));
                QVERIFY(history->property("text").toString().contains(qEnvironmentVariable("FORGEPILOT_SKILLS_HASH")));
            }
        }
        QFile receipt(qEnvironmentVariable("FORGEPILOT_SKILLS_RECEIPT"));
        QVERIFY(!ui.missions.taskId().isEmpty() && receipt.open(QIODevice::WriteOnly));
        QCOMPARE(receipt.write(ui.missions.taskId().toUtf8()), ui.missions.taskId().size());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void realWorkbenchProjectStart()
    {
        const auto url = qEnvironmentVariable("FORGEPILOT_START_URL");
        if (url.isEmpty()) QSKIP("Run the project-start desktop integration with a local Mission backend");
        const auto mode = qEnvironmentVariable("FORGEPILOT_START_MODE");
        const auto path = qEnvironmentVariable("FORGEPILOT_START_REPO");
        QVERIFY(QStringList({"directory", "starter", "unborn", "existing"}).contains(mode));
        const bool needsCommit = mode == "directory" || mode == "unborn";
        Ui ui{QUrl(url)};
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", "用 C++ 和 CMake 创建命令行计算器，注册并运行 CTest。");
        ui.find("missionRepositoryInput")->setProperty("text", path);
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY_WITH_TIMEOUT(ui.missions.creationReady() || !ui.missions.creationError().isEmpty(), 30000);
        QVERIFY2(ui.missions.creationReady(), qPrintable(ui.missions.creationError()));
        const auto firstPreview = ui.missions.creationPreview();
        const auto plan = firstPreview.value("initialization").toMap();
        auto *confirm = ui.find("missionInitializationConfirmation");
        auto *create = ui.find("missionCreateButton");
        QVERIFY(confirm && create);
        QCOMPARE(confirm->isVisible(), needsCommit);
        QCOMPARE(plan.value("kind").toString(), mode);
        const auto summary = ui.find("missionBaselineSummary")->property("text").toString();
        QVERIFY(summary.contains(plan.value("target_path").toString()));
        for (const auto &file : plan.value("preserved_files").toStringList())
            QVERIFY2(summary.contains(file), qPrintable(file));
        if (mode == "existing") QVERIFY(summary.contains("实际基线：HEAD"));
        if (mode != "directory") QVERIFY(summary.contains(plan.value("original_branch").toString()));
        if (mode == "directory") {
            QVERIFY(!QFileInfo::exists(path + "/.git"));
            QVERIFY(!create->isEnabled());
            QVERIFY(ui.click(confirm));
            QVERIFY(ui.click("missionCancelPreviewButton"));
            QTRY_VERIFY(!ui.missions.creationReady());
            QVERIFY(!QFileInfo::exists(path + "/.git"));
            QVERIFY(ui.click("missionPreviewButton"));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.creationReady(), 30000);
            QVERIFY(!QFileInfo::exists(path + "/.git"));
        }
        if (needsCommit) {
            QVERIFY(!confirm->property("checked").toBool());
            QVERIFY(!create->isEnabled());
            QVERIFY(ui.find("missionInitializationWarning")->isVisible());
            QVERIFY(ui.click(confirm));
        }
        QTRY_VERIFY(create->isEnabled());
        QVERIFY(ui.click(create));
        QTRY_VERIFY_WITH_TIMEOUT(!ui.missions.taskId().isEmpty() || !ui.missions.creationError().isEmpty(), 30000);
        QVERIFY2(!ui.missions.taskId().isEmpty(), qPrintable(ui.missions.creationError()));
        QJsonObject receipt{{"task_id", ui.missions.taskId()}, {"preview", QJsonObject::fromVariantMap(firstPreview)}};
        if (mode == "directory") {
            QFile head(path + "/.git/HEAD");
            QVERIFY(head.open(QIODevice::ReadOnly));
            const auto ref = head.readAll().trimmed();
            QVERIFY(ref.startsWith("ref: refs/heads/"));
            const auto branch = QString::fromUtf8(ref.sliced(QByteArrayLiteral("ref: refs/heads/").size()));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.approval()->available() || ui.missions.status() == "failed", 60000);
            QVERIFY2(ui.missions.approval()->available(), qPrintable(ui.missions.error()));
            QVERIFY(ui.click("workflowAttentionButton"));
            QTRY_VERIFY(ui.find("missionApproveButton") && ui.find("missionApproveButton")->isEnabled());
            QVERIFY(ui.click("missionApproveButton"));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.status() == "succeeded" || ui.missions.status() == "failed", 150000);
            QCOMPARE(ui.missions.status(), QString("succeeded"));
            QTRY_VERIFY(ui.missions.synchronized());
            if (auto *close = ui.find("workflowDetailsClose"); close && close->isVisible())
                QVERIFY(ui.click(close));
            // The delivery stage selects its single node. The final SSE refresh can
            // replace the stage delegate while the viewport is scrolling to it.
            QTRY_VERIFY_WITH_TIMEOUT([&] {
                if (auto *mode = ui.find("missionDeliveryMode"); mode && mode->isVisible()) return true;
                auto *stage = ui.find("workflowStage", "stageId", "delivery");
                if (stage && stage->isVisible()) ui.click(stage);
                return false;
            }(), 10000);
            ui.find("missionDeliveryMode")->setProperty("currentIndex", 3);
            ui.find("missionDeliveryTarget")->setProperty("text", branch);
            QVERIFY(ui.click("missionDeliveryPreviewButton"));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.delivery()->canConfirm(), 20000);
            QCOMPARE(ui.missions.delivery()->preview().value("target_branch").toString(), branch);
            QVERIFY(ui.click("missionDeliveryConfirmButton"));
            QTRY_VERIFY(ui.find("missionDeliveryDialogConfirmButton"));
            QVERIFY(ui.click("missionDeliveryDialogConfirmButton"));
            QTRY_COMPARE_WITH_TIMEOUT(ui.missions.delivery()->result().value("mode").toString(), QString("squash"), 30000);
            receipt["delivery"] = QJsonObject::fromVariantMap(ui.missions.delivery()->result());
        }
        receipt["status"] = ui.missions.status();
        QFile file(qEnvironmentVariable("FORGEPILOT_UI_OUTPUT") + "/" + mode + ".json");
        QVERIFY(file.open(QIODevice::WriteOnly));
        QVERIFY(file.write(QJsonDocument(receipt).toJson()) > 0);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void realWorkbenchPlanDecision_data()
    {
        QTest::addColumn<bool>("approve");
        QTest::newRow("reject") << false;
        QTest::newRow("approve") << true;
    }
    void realWorkbenchPlanDecision()
    {
        const auto url = qEnvironmentVariable("FORGEPILOT_PLAN_URL");
        if (url.isEmpty()) QSKIP("Run run_workbench_plan_integration.py with the local Mission backend");
        QFETCH(bool, approve);
        Ui ui{QUrl(url)};
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", approve
            ? "Fix negative input behavior" : "Review a proposed fix for negative inputs");
        ui.find("missionRepositoryInput")->setProperty("text", qEnvironmentVariable("FORGEPILOT_PLAN_REPO"));
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY_WITH_TIMEOUT(ui.missions.creationReady(), 20000);
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_VERIFY_WITH_TIMEOUT(ui.missions.approval()->available(), 30000);
        QVERIFY(ui.click("workflowAttentionButton"));
        const auto button = approve ? "missionApproveButton" : "missionRejectButton";
        QTRY_VERIFY(ui.find(button) && ui.find(button)->isVisible() && ui.find(button)->isEnabled());
        const auto review = ui.missions.approval()->review();
        auto *details = ui.find("missionApprovalDetails");
        QVERIFY(details && details->isVisible());
        const auto shown = details->property("text").toString();
        QVERIFY(shown.contains("Implement the bounded behavior and verify it"));
        for (const auto key : {"task_spec_hash", "plan_hash", "scope_hash"}) {
            QCOMPARE(review.value(key).toString().size(), 64);
            QVERIFY(shown.contains(review.value(key).toString()));
        }
        const QString decision = approve ? "approved" : "rejected";
        QVERIFY(ui.capture(decision + "-review"));
        if (!approve) {
            // A second client attempts to approve an obsolete package while the user reads it.
            MissionApi staleClient;
            QVERIFY(staleClient.setBaseUrl(QUrl(url)));
            QSignalSpy errors(&staleClient, &MissionApi::requestError);
            QJsonObject stale{{"decision", "approved"}, {"expected_revision", ui.missions.revision() - 1}};
            for (const auto key : {"task_spec_hash", "plan_hash", "scope_hash"})
                stale[key] = review.value(key).toString();
            staleClient.approvalRequest(ui.missions.taskId(), stale);
            QTRY_COMPARE(errors.size(), 1);
            QCOMPARE(errors[0][4].toString(), "mission_revision_conflict");
            stale["expected_revision"] = ui.missions.revision();
            stale["plan_hash"] = QString(64, '0');
            staleClient.approvalRequest(ui.missions.taskId(), stale);
            QTRY_COMPARE(errors.size(), 2);
            QCOMPARE(errors[1][4].toString(), "mission_approval_conflict");
        }
        QVERIFY(ui.click(button));
        if (!approve) {
            QTRY_VERIFY(ui.find("missionRejectConfirm") && ui.find("missionRejectConfirm")->isVisible());
            QVERIFY(ui.click("missionRejectConfirm"));
        }
        QTRY_COMPARE_WITH_TIMEOUT(ui.missions.status(), approve ? QString("succeeded") : QString("cancelled"), 90000);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.capture(decision + "-result"));
        QVariantMap delivery;
        if (approve) {
            QVERIFY(ui.expandStage("delivery"));
            QTRY_VERIFY(ui.find("workflowNode", "nodeId", "delivery_bundle"));
            QVERIFY(ui.chooseNode("delivery_bundle"));
            QTRY_VERIFY(ui.find("missionDeliveryMode") && ui.find("missionDeliveryMode")->isVisible());
            ui.find("missionDeliveryMode")->setProperty("currentIndex", 3); // squash
            ui.find("missionDeliveryTarget")->setProperty("text", "main");
            QVERIFY(ui.click("missionDeliveryPreviewButton"));
            QTRY_VERIFY_WITH_TIMEOUT(ui.missions.delivery()->canConfirm(), 15000);
            QCOMPARE(ui.missions.delivery()->preview().value("target_branch").toString(), QString("main"));
            QVERIFY(ui.click("missionDeliveryConfirmButton"));
            QTRY_VERIFY(ui.find("missionDeliveryDialogConfirmButton"));
            QVERIFY(ui.capture("delivery-confirmation"));
            QVERIFY(ui.click("missionDeliveryDialogConfirmButton"));
            QTRY_COMPARE_WITH_TIMEOUT(ui.missions.delivery()->result().value("mode").toString(), QString("squash"), 15000);
            delivery = ui.missions.delivery()->result();
            QVERIFY(ui.capture("delivered"));
        }
        QFile receipt(qEnvironmentVariable("FORGEPILOT_UI_OUTPUT") + "/" + decision + ".json");
        QVERIFY(receipt.open(QIODevice::WriteOnly));
        receipt.write(QJsonDocument(QJsonObject{{"task_id", ui.missions.taskId()}, {"status", ui.missions.status()},
            {"review", QJsonObject::fromVariantMap(review)}, {"delivery", QJsonObject::fromVariantMap(delivery)}}).toJson());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void scopeExpansionFromMain()
    {
        const auto backend = qEnvironmentVariable("FORGEPILOT_SCOPE_URL");
        if (backend.isEmpty()) QSKIP("Run client/tests/run_scope_expansion_integration.py for the local backend");
        const auto mode = qEnvironmentVariable("FORGEPILOT_SCOPE_MODE");
        const bool repair = mode == "approve";
        const QString writer = repair ? "repair_1" : "implementer";
        Ui ui{QUrl(backend)};
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.find("missionRequestInput")->setProperty("text", "Clamp negative inputs via a shared header");
        ui.find("missionRepositoryInput")->setProperty("text", qEnvironmentVariable("FORGEPILOT_SCOPE_REPOSITORY"));
        QVERIFY(ui.click("missionPreviewButton"));
        QTRY_VERIFY_WITH_TIMEOUT(ui.missions.creationReady(), 20000);
        QVERIFY(ui.click("missionCreateButton"));
        QTRY_VERIFY_WITH_TIMEOUT(ui.missions.approval()->available(), 30000);
        const auto task = ui.missions.taskId();
        QVERIFY(!task.isEmpty());
        QVERIFY(ui.click("workflowAttentionButton"));
        QTRY_VERIFY(ui.find("missionApproveButton") && ui.find("missionApproveButton")->isEnabled());
        QVERIFY(ui.click("missionApproveButton"));
        auto pausedWriter = [&] {
            for (int i = 0; i < ui.missions.graph()->count(); ++i) {
                const auto row = ui.missions.graph()->get(i);
                if (row.value("nodeId") == writer) return row.value("status") == "awaiting_human";
            }
            return false;
        };
        QTRY_VERIFY_WITH_TIMEOUT(pausedWriter() && ui.missions.synchronized(), 90000);
        auto *page = ui.find("workflowPage");
        QVERIFY(page);
        // The QML graph publishes its stages after the controller snapshot commits.
        QTRY_COMPARE(page->property("attentionNodeId").toString(), writer);
        if (repair) {
            QTRY_VERIFY(ui.find("workflowAttentionButton")->isEnabled());
            QVERIFY(ui.click("workflowAttentionButton"));
        } else {
            if (page->property("detailsVisible").toBool()) {
                QVERIFY(ui.click("workflowDetailsClose"));
                QTRY_VERIFY(!page->property("detailsVisible").toBool());
            }
            QVERIFY(ui.expandStage("implementation"));
            // The ListView can create its delegate before the expanded stage is visible.
            QPointer<QQuickItem> node;
            QVERIFY(QTest::qWaitFor([&] {
                node = ui.find("workflowNode", "nodeId", writer);
                return node && node->isVisible() && node->isEnabled() && node->width() > 0 && node->height() > 0;
            }, 5000));
            QVERIFY(ui.click(node));
        }
        QTRY_COMPARE(page->property("selectedNodeId").toString(), writer);
        auto findVisible = [&](const QString &id) {
            auto *item = ui.find(id);
            return item && item->isVisible();
        };
        if (mode == "legacy") {
            QTRY_VERIFY(ui.find("workflowReadableText", "text", "Please allow clamp.hpp for STEP-1"));
            QVERIFY(showsText(ui.find("workflowAttention"), "Please allow clamp.hpp for STEP-1"));
            QVERIFY(findVisible("workflowPauseGuidance"));
            QVERIFY(findVisible("workflowScopeCancel"));
            QVERIFY(!findVisible("workflowScopeApprove"));
            QVERIFY(!findVisible("workflowScopeReject"));
            QVERIFY(!findVisible("workflowRecoveryPreview"));
        } else {
            QTRY_VERIFY(findVisible("workflowScopeApprove"));
            QVERIFY(showsText(ui.find("workflowAttention"), "文件扩围待审批"));
            QVERIFY(findVisible("workflowScopeReject"));
            QVERIFY(!findVisible("workflowRecoveryPreview"));
            auto displayed = [&](const QString &id) {
                auto *block = ui.find(id);
                return block && block->isVisible() ? block->property("value").toString() : QString{};
            };
            QVERIFY(displayed("workflowScopeOriginal").contains("src/**"));
            const auto files = displayed("workflowScopeFiles");
            for (const auto text : {"clamp.hpp", "STEP-1", "AC-1", "Share the clamp implementation"})
                QVERIFY2(files.contains(text), qPrintable(files));
            auto *approval = ui.missions.approval();
            const auto checkpoint = approval->scopeExpansion().value("checkpoint_id").toString();
            QVERIFY(!checkpoint.isEmpty());
            QVERIFY(displayed("workflowScopeReplay").contains(checkpoint));
            QVERIFY(displayed("workflowScopeDiff").contains("// awaiting approval for header"));
            QVERIFY(ui.capture("writer-request"));
            ui.reveal(ui.find("workflowScopeDiff"));
            QVERIFY(ui.capture("writer-replay-and-diff"));
            if (repair) {
                const auto revision = ui.missions.revision();
                QVERIFY(ui.click("workflowScopeApprove"));
                QTRY_VERIFY_WITH_TIMEOUT(approval->scopeAvailable() && ui.missions.revision() > revision, 15000);
                QCOMPARE(ui.missions.status(), QString("awaiting_human"));
                QVERIFY(displayed("workflowScopeReplay").contains(checkpoint));
            }
            // Two physical clicks at the same position before the request resolves.
            auto *action = ui.find(repair ? "workflowScopeApprove" : "workflowScopeReject");
            QVERIFY(action && action->isVisible() && action->isEnabled());
            // Refresh can reset the details scroll while QML is laying out the new proposal.
            // Send both clicks only once the button's center is in the actual viewport.
            auto revealDecision = [&] {
                ui.reveal(action);
                const QPointF center(action->width() / 2, action->height() / 2);
                for (auto *parent = action->parentItem(); parent; parent = parent->parentItem())
                    if (parent->clip() && !parent->contains(action->mapToItem(parent, center))) return false;
                return ui.window->contentItem()->contains(action->mapToScene(center));
            };
            QTRY_VERIFY(revealDecision());
            const auto point = action->mapToScene(QPointF(action->width() / 2, action->height() / 2)).toPoint();
            QTest::mouseClick(ui.window, Qt::LeftButton, Qt::NoModifier, point);
            QTest::mouseClick(ui.window, Qt::LeftButton, Qt::NoModifier, point);
            if (repair) {
                QTRY_VERIFY_WITH_TIMEOUT(!page->property("selectionPinned").toBool(), 15000);
                QTRY_COMPARE_WITH_TIMEOUT(ui.missions.status(), QString("succeeded"), 90000);
                QTRY_COMPARE(page->property("selectedNodeId").toString(), QString("delivery_bundle"));
                QTRY_VERIFY(findVisible("missionDeliveryPreviewButton"));
                QTRY_VERIFY(ui.find("missionDeliveryPreviewButton")->isEnabled());
                QVERIFY(ui.click("missionDeliveryPreviewButton"));
                QTRY_VERIFY_WITH_TIMEOUT(ui.missions.delivery()->canConfirm(), 15000);
                QVERIFY(ui.capture("delivery"));
            } else {
                QTRY_COMPARE_WITH_TIMEOUT(approval->scopeExpansion().value("status").toString(), QString("rejected"), 15000);
                QVERIFY(!approval->scopeAvailable());
                QTRY_VERIFY(showsText(ui.find("workflowAttention"), "扩围申请已拒绝"));
                QVERIFY(!findVisible("workflowScopeApprove"));
                QVERIFY(!findVisible("workflowScopeReject"));
                QVERIFY(!findVisible("workflowRecoveryPreview"));
                QVERIFY(displayed("workflowScopeDiff").contains("// awaiting approval for header"));
                QVERIFY(ui.capture("rejected"));
            }
        }
        if (!repair) {
            QVERIFY(ui.click("workflowScopeCancel"));
            QVERIFY(ui.click("workflowCancelConfirm"));
            QTRY_COMPARE_WITH_TIMEOUT(ui.missions.status(), QString("cancelled"), 15000);
        }
        QCOMPARE(ui.missions.taskId(), task);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void retryClickUsesCurrentRevisionAndRefreshesActionsAfterConflict()
    {
        Fixture fixture;
        const QString selected = "root_cause_analysis";
        const auto setActions = [&](qint64 revision, const QJsonArray &actions) {
            fixture.setPhase("retryable", selected, revision);
            for (auto entry : fixture.nodes) {
                auto node = entry.toObject();
                node["retry_actions"] = QJsonArray{};
                if (node["node_id"] == selected) {
                    node["status"] = "retryable";
                    node["retry_actions"] = actions;
                }
                entry = node;
            }
        };
        setActions(8, {"retry"});
        QList<Request> retries;
        fixture.intercept = [&](const Request &r) {
            if (r.path.endsWith("/retry")) { retries.append(r); return true; }
            return false;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        // WorkflowPage derives the button's visibility in a deferred snapshot refresh.
        auto *attention = ui.find("workflowAttentionButton");
        QVERIFY(attention);
        QTRY_VERIFY(attention->isVisible() && attention->isEnabled());
        QVERIFY(ui.click(attention));
        auto *retry = ui.find("workflowRetryNode");
        auto *resume = ui.find("workflowRecoveryPreview");
        QVERIFY(retry && resume);
        QTRY_VERIFY(retry->isVisible());
        QVERIFY(!resume->isVisible());
        QVERIFY(ui.click(retry));
        QTRY_VERIFY(!retry->isEnabled());
        const auto center = retry->mapToScene(QPointF(retry->width() / 2, retry->height() / 2)).toPoint();
        QTest::mouseClick(ui.window, Qt::LeftButton, Qt::NoModifier, center);
        QTRY_COMPARE(retries.size(), 1);
        QCOMPARE(retries.first().body, (QJsonObject{{"node_id", selected}, {"expected_revision", 8}}));

        setActions(9, {});
        Source::json(retries.first(), {{"error", QJsonObject{{"code", "mission_revision_conflict"},
            {"message", "Changed"}, {"details", QJsonArray{}}, {"task_id", MissionId}}}}, 409);
        QTRY_COMPARE(ui.missions.revision(), 9);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(!retry->isVisible());
        QVERIFY(!resume->isVisible());
        ui.missions.retry(selected);
        QVERIFY(!ui.missions.busy());
        setActions(10, {"resume"});
        ui.missions.refresh();
        QTRY_VERIFY(resume->isVisible() && resume->isEnabled());
        QVERIFY(!retry->isVisible());
        QCOMPARE(retries.size(), 1);
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void plainPauseCannotAuthorizeFilesOrCancelAnotherRevision()
    {
        Fixture fixture;
        const QString reason = "请批准修改 include/math.hpp，完成 STEP-2。";
        auto pause = [&](int revision) {
            fixture.setPhase("awaiting_human", "implementer", revision);
            fixture.mission["review"] = QJsonValue::Null;
            fixture.mission["recovery_required"] = true;
            for (auto entry : fixture.nodes) {
                auto node = entry.toObject();
                if (node["node_id"] != "implementer") continue;
                auto result = nodeResult({});
                result["status"] = "awaiting_human";
                result["decision_summary"] = reason;
                node["result"] = result;
                node["pending_action"] = QJsonValue::Null;
                entry = node;
            }
        };
        pause(8);
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QTRY_VERIFY(showsText(ui.find("workflowAttention"), reason));
        QVERIFY(ui.click("workflowAttentionButton"));
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), reason));
        QVERIFY(!ui.find("workflowScopeApprove")->isVisible());
        QVERIFY(!ui.find("workflowScopeReject")->isVisible());
        QVERIFY(!ui.find("workflowRecoveryPreview")->isVisible());
        QVERIFY(ui.click("workflowScopeCancel"));
        QTRY_VERIFY(ui.find("workflowCancelConfirm")->isVisible());
        pause(9);
        ui.missions.refresh();
        QTRY_COMPARE(ui.missions.revision(), 9);
        QTRY_VERIFY(!ui.find("workflowCancelConfirm") || !ui.find("workflowCancelConfirm")->isVisible()
                    || !ui.find("workflowCancelConfirm")->isEnabled());
        for (const auto &request : fixture.source.requests) {
            if (request.path.startsWith("/api/v2/missions/"))
                QCOMPARE(request.method, "GET");
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void blockedModelRecoveryExplainsWhyOnlyAfterPreview()
    {
        Fixture fixture;
        const QString analyst = "root_cause_analysis";
        fixture.setPhase("interrupted", analyst);
        fixture.mission["recovery_required"] = true;
        for (auto entry : fixture.nodes) {
            auto node = entry.toObject();
            if (node["node_id"] != analyst) continue;
            node["status"] = "interrupted";
            node["retry_actions"] = QJsonArray{"resume"};
            entry = node;
        }
        const QString reason = "无法确定剩余模型预算，请重新创建任务。";
        QList<QJsonObject> resumePosts;
        fixture.intercept = [&](const Request &request) {
            if (!request.path.endsWith("/resume")) return false;
            resumePosts.append(request.body);
            Source::json(request, {{"mission", fixture.mission}, {"recovery", QJsonObject{
                {"task_id", MissionId}, {"revision", fixture.revision()}, {"token", ""},
                {"blocked_reason", "model_budget_unavailable"}, {"blocked_detail", reason},
                {"blocked_node_id", analyst}, {"requires_confirmation", false},
                {"checks", QJsonArray{}}, {"actions", QJsonArray{}}}}}, 202);
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.click("workflowAttentionButton"));
        QVERIFY(!showsText(ui.find("workflowDetails"), "重新创建任务"));
        QVERIFY(resumePosts.isEmpty());
        QVERIFY(ui.click("workflowRecoveryPreview"));
        QTRY_VERIFY(showsText(ui.find("workflowDetails"), reason));
        QVERIFY(ui.find("workflowRecoveryPlan")->property("value").toString().contains(analyst));
        QVERIFY(!ui.find("workflowRecoveryConfirm")->isVisible());
        QCOMPARE(resumePosts, (QList<QJsonObject>{{{"expected_revision", 8}}}));
        QVERIFY(fixture.approvals.isEmpty());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void interruptedApprovalCanPreviewAndConfirmRecoveryWithoutResumeAction()
    {
        Fixture fixture; fixture.setPhase("awaiting_human", "execution_approval");
        fixture.mission["recovery_required"] = true;
        for (auto entry : fixture.nodes) {
            auto node = entry.toObject();
            node["retry_actions"] = QJsonArray{};
            entry = node;
        }
        QList<QJsonObject> resumePosts;
        fixture.intercept = [&](const Request &request) {
            if (!request.path.endsWith("/resume")) return false;
            resumePosts.append(request.body);
            if (!request.body.contains("recovery_token")) {
                fixture.setPhase("awaiting_human", "execution_approval", 9);
                fixture.mission["recovery_required"] = true;
                Source::json(request, {{"mission", fixture.mission},
                    {"recovery", QJsonObject{{"task_id", MissionId}, {"revision", 9},
                        {"token", QString(64, 'e')}, {"blocked_reason", QJsonValue::Null},
                        {"checks", QJsonArray{"workspace_unchanged"}},
                        {"actions", QJsonArray{QJsonObject{{"node_id", "execution_approval"}, {"action", "execution_approval"}}}}}}}, 202);
            } else {
                fixture.setPhase("running", "baseline_capture", 10);
                Source::json(request, {{"mission", fixture.mission}, {"recovery", QJsonValue::Null}}, 202);
            }
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QCOMPARE(ui.missions.status(), QString("awaiting_human"));
        QVERIFY(!ui.missions.approval()->available());
        bool checkedApprovalNode = false;
        for (int i = 0; i < ui.missions.graph()->count(); ++i) {
            const auto node = ui.missions.graph()->get(i);
            if (node.value("nodeId").toString() != "execution_approval") continue;
            QVERIFY(node.value("actions").toStringList().isEmpty());
            checkedApprovalNode = true;
        }
        QVERIFY(checkedApprovalNode);
        QVERIFY(ui.click("workflowAttentionButton"));
        QTRY_VERIFY(ui.find("workflowRecoveryPreview"));
        QTRY_VERIFY(ui.find("workflowRecoveryPreview")->isVisible());
        QVERIFY(ui.find("workflowRecoveryPreview")->isEnabled());
        QVERIFY(ui.click("workflowRecoveryPreview"));
        QTRY_COMPARE(ui.missions.revision(), 9);
        QTRY_VERIFY(ui.missions.synchronized());
        QCOMPARE(resumePosts.size(), 1);
        QCOMPARE(resumePosts.first().value("expected_revision").toInteger(), 8);
        QVERIFY(!resumePosts.first().contains("recovery_token"));
        QTRY_VERIFY(ui.find("workflowRecoveryConfirm"));
        QTRY_VERIFY(ui.find("workflowRecoveryConfirm")->isVisible());
        QVERIFY(ui.find("workflowRecoveryConfirm")->isEnabled());
        QVERIFY(ui.click("workflowRecoveryConfirm"));
        QTRY_COMPARE(ui.missions.revision(), 10);
        QTRY_COMPARE(ui.missions.status(), QString("running"));
        QCOMPARE(resumePosts.size(), 2);
        QCOMPARE(resumePosts.last().value("expected_revision").toInteger(), 9);
        QCOMPARE(resumePosts.last().value("recovery_token").toString(), QString(64, 'e'));
        QCOMPARE(fixture.approvals.size(), 0);
        QVERIFY(ui.missions.recovery().isEmpty());
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void deliveryRequiresPreviewAndExplicitConfirmation()
    {
        Fixture fixture; fixture.setPhase("succeeded", ""); Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage("delivery"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "delivery_bundle"));
        QVERIFY(ui.chooseNode("delivery_bundle"));
        QTRY_VERIFY(ui.find("missionDeliveryPreviewButton"));
        auto *preview = ui.find("missionDeliveryPreviewButton");
        QTRY_VERIFY(preview->isEnabled());
        QVERIFY(ui.click(preview));
        QTRY_VERIFY(ui.missions.delivery()->canConfirm());
        QCOMPARE(fixture.deliveries.size(), 1);
        QCOMPARE(fixture.deliveries.first().value("expected_revision").toInteger(), 8);
        QVERIFY(!fixture.deliveries.first().contains("token"));
        QVERIFY(ui.click("missionDeliveryConfirmButton"));
        QTRY_VERIFY(ui.find("missionDeliveryDialogConfirmButton"));
        QCOMPARE(fixture.deliveries.size(), 1);
        QVERIFY(ui.click("missionDeliveryDialogConfirmButton"));
        QTRY_VERIFY(fixture.pendingConfirmation.socket);
        QCOMPARE(fixture.deliveries.size(), 2);
        QCOMPARE(fixture.deliveries.last().value("expected_revision").toInteger(), 9);
        QCOMPARE(fixture.deliveries.last().value("token").toString(), QString(64, 'f'));
        ui.missions.delivery()->confirm();
        QTest::qWait(30);
        QCOMPARE(fixture.deliveries.size(), 2);
        fixture.setPhase("succeeded", "", 10);
        Source::json(fixture.pendingConfirmation, {{"mission", fixture.mission},
            {"delivery", QJsonObject{{"mode", "patch"}, {"patch", QJsonObject{{"path", "D:/fixture/change.patch"}}}}}});
        QTRY_COMPARE(ui.missions.delivery()->result().value("mode").toString(), QString("patch"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void deliveryPanelVerifiesInterruptedSquash_data()
    {
        QTest::addColumn<QString>("outcome");
        QTest::addColumn<QString>("label");
        QTest::newRow("published") << QString("completed") << QString("合并已完成");
        QTest::newRow("rolled-back") << QString("restored") << QString("目标已恢复原状");
        QTest::newRow("different") << QString("manual_inspection") << QString("需要人工检查");
    }
    void deliveryPanelVerifiesInterruptedSquash()
    {
        QFETCH(QString, outcome);
        QFETCH(QString, label);
        const bool manual = outcome == "manual_inspection";
        const QString branch = "release/fix", reason = "目标工作区有未提交的差异。";
        const QString parent(40, 'a'), published(40, 'b'), token(64, 'c');
        const auto target = outcome == "completed" ? published : parent;
        Fixture fixture;
        fixture.setPhase("succeeded", "");
        fixture.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/delivery")) return false;
            fixture.deliveries.append(r.body);
            QJsonObject evidence{{"outcome", outcome}, {"target_branch", branch}};
            if (r.body.contains("token")) {
                fixture.setPhase("succeeded", "", fixture.revision() + 1);
                evidence["mode"] = "squash";
                evidence["status"] = outcome == "completed" ? "delivered" : "active";
                evidence["target_commit"] = target;
                if (outcome == "completed") evidence["commit"] = target;
            } else {
                evidence["task_id"] = MissionId;
                evidence["token"] = token;
                evidence["task_commit"] = QString(40, 'd');
                evidence["parent_commit"] = parent;
                evidence["delivery_commit"] = published;
                evidence["current_target_commit"] = target;
                evidence["target_clean"] = !manual;
                evidence["file_hashes"] = QJsonObject{};
                if (manual) evidence["reason"] = reason;
            }
            Source::json(r, {{"mission", fixture.mission}, {"delivery", evidence}});
            return true;
        };
        Ui ui(fixture);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage("delivery"));
        QVERIFY(ui.chooseNode("delivery_bundle"));
        auto *mode = ui.find("missionDeliveryMode"); QVERIFY(mode);
        mode->setProperty("currentIndex", 5);
        QCOMPARE(mode->property("currentText").toString(), QString("核验中断的合并"));
        QVERIFY(ui.click("missionDeliveryPreviewButton"));
        QTRY_COMPARE(fixture.deliveries.size(), 1);
        QCOMPARE(fixture.deliveries.first(), (QJsonObject{{"expected_revision", 8}, {"mode", "recover"}}));
        auto *preview = ui.find("missionDeliveryPreviewDetails"); QVERIFY(preview);
        QTRY_VERIFY(preview->isVisible());
        QTRY_VERIFY(ui.missions.delivery()->canPreview());
        const auto details = preview->property("text").toString();
        QVERIFY(details.contains(label) && details.contains(branch) && details.contains(target));
        if (manual) {
            QVERIFY(details.contains(reason));
            QVERIFY(!ui.missions.delivery()->canConfirm());
            auto *confirm = ui.find("missionDeliveryConfirmButton"); QVERIFY(confirm);
            QVERIFY(!confirm->isVisible());
            QVERIFY(ui.click("missionDeliveryPreviewButton"));
            QTRY_COMPARE(fixture.deliveries.size(), 2);
            QVERIFY(!fixture.deliveries.last().contains("token"));
        } else {
            QVERIFY(ui.click("missionDeliveryConfirmButton"));
            auto *accept = ui.find("missionDeliveryDialogConfirmButton"); QVERIFY(accept);
            QVERIFY(accept->property("text").toString().contains(label));
            QVERIFY(ui.click(accept));
            QTRY_COMPARE(fixture.deliveries.size(), 2);
            QCOMPARE(fixture.deliveries.last(), (QJsonObject{{"expected_revision", 8}, {"mode", "recover"}, {"token", token}}));
            auto *result = ui.find("missionDeliveryResultDetails"); QVERIFY(result);
            QTRY_VERIFY(result->isVisible());
            QVERIFY(result->property("text").toString().contains(label));
            QVERIFY(!ui.missions.delivery()->canConfirm());
        }
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void narrowWindowReturnsFromDetailsToTheSameSelectedNode()
    {
        Fixture fixture; Ui ui(fixture, 860, 640);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        auto *page = ui.find("workflowPage"); QVERIFY(page);
        QVERIFY(page->property("compactLayout").toBool());
        QVERIFY(ui.expandStage("implementation"));
        QVERIFY(ui.capture("workflow-graph-narrow"));
        QVERIFY(ui.chooseNode("implementer"));
        QTRY_VERIFY(page->property("detailsVisible").toBool());
        auto *back = ui.find("workflowDetailsClose"); QVERIFY(back);
        QTRY_VERIFY(back->isVisible());
        QVERIFY(ui.capture("workflow-details-narrow"));
        QVERIFY(ui.click(back));
        QTRY_VERIFY(!page->property("detailsVisible").toBool());
        QCOMPARE(page->property("selectedNodeId").toString(), QString("implementer"));
        QVERIFY(ui.find("workflowGraph")->isVisible());
        QVERIFY(ui.chooseNode("implementer"));
        QTRY_VERIFY(page->property("detailsVisible").toBool());
        QCOMPARE(page->property("selectedNodeId").toString(), QString("implementer"));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
    void keyboardFocusRevealsLaterRepairNodesInNarrowWindow()
    {
        Fixture fixture; fixture.setPhase("succeeded", ""); Ui ui(fixture, 860, 640);
        QVERIFY2(ui.load(), qPrintable(ui.warnings.join('\n')));
        QVERIFY(ui.click("agentWorkbenchModeButton"));
        ui.missions.selectMission(MissionId);
        QTRY_VERIFY(ui.missions.synchronized());
        QVERIFY(ui.expandStage("verification"));
        QTRY_VERIFY(ui.find("workflowNode", "nodeId", "reviewer_1"));
        auto *earlier = ui.find("workflowNode", "nodeId", "reviewer_1");
        earlier->forceActiveFocus(Qt::TabFocusReason);
        QTRY_VERIFY(earlier->hasActiveFocus());
        QTest::keyClick(ui.window, Qt::Key_Tab);
        auto focusedNodeVisible = [&] {
            auto *focused = qobject_cast<QQuickItem *>(ui.window->activeFocusItem());
            if (!focused || focused->objectName() != "workflowNode" || focused->property("nodeId").toString() != "repair_2") return false;
            for (auto *parent = focused->parentItem(); parent; parent = parent->parentItem()) {
                if (!parent->clip()) continue;
                const auto rect = focused->mapRectToItem(parent, QRectF(0, 0, focused->width(), focused->height()));
                if (rect.left() < -1 || rect.top() < -1 || rect.right() > parent->width() + 1 || rect.bottom() > parent->height() + 1) return false;
            }
            return true;
        };
        auto focusDiagnostic = [&] {
            auto *focused = ui.window->activeFocusItem();
            if (!focused) return QString("No active focus item");
            QString detail = "Focused " + focused->objectName() + " node=" + focused->property("nodeId").toString();
            for (auto *parent = focused->parentItem(); parent; parent = parent->parentItem()) {
                if (!parent->clip()) continue;
                const auto rect = focused->mapRectToItem(parent, QRectF(0, 0, focused->width(), focused->height()));
                detail += QString(" | clip %1 %2x%3 item=(%4,%5,%6,%7)").arg(parent->metaObject()->className())
                    .arg(parent->width()).arg(parent->height()).arg(rect.x()).arg(rect.y()).arg(rect.width()).arg(rect.height());
            }
            return detail;
        };
        QTRY_VERIFY2(focusedNodeVisible(), qPrintable(focusDiagnostic()));
        QVERIFY2(ui.warnings.isEmpty(), qPrintable(ui.warnings.join('\n')));
    }
};
int main(int argc, char **argv)
{
    if (argc > 1 && QByteArray(argv[1]) == "--runtime-config-fixture") {
        QCoreApplication application(argc, argv); return runtimeConfigFixture();
    }
#ifdef Q_OS_WIN
    if (qEnvironmentVariableIsEmpty("QT_QPA_FONTDIR"))
        qputenv("QT_QPA_FONTDIR", QDir(qEnvironmentVariable("WINDIR", "C:/Windows")).filePath("Fonts").toUtf8());
#endif
    QGuiApplication application(argc, argv);
    WorkflowQmlTests tests; return QTest::qExec(&tests, argc, argv);
}
#include "tst_workflow_qml.moc"
