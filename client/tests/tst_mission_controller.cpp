#include <QtTest>
#include <QFile>
#include <QAbstractItemModelTester>
#include <QUrlQuery>
#include "HttpFixture.h"
#include "controllers/MissionController.h"
#include "network/MissionProtocol.h"
#define EXPECT_EQ(actual, expected) do { QTest::qCompare(actual, expected, #actual, #expected, __FILE__, __LINE__); } while (false)

namespace {
QJsonObject protocolExample(const char *name)
{
    QFile file(QString(FORGEPILOT_SOURCE_DIR) + "/protocol/examples.json");
    if (!file.open(QIODevice::ReadOnly)) qFatal("Cannot open canonical protocol examples");
    return QJsonDocument::fromJson(file.readAll()).object().value(name).toObject();
}
QJsonObject mission(const QString &task = A, qint64 revision = 8, const QString &status = "awaiting_human")
{
    auto body = protocolExample("mission_query_response");
    body.insert("task_id", task); body.insert("current_revision", revision); body.insert("status", status);
    body.insert("last_event_id", task + ':' + QString::number(revision));
    auto review = body.value("review").toObject(); review.insert("task_id", task); review.insert("revision", revision);
    body.insert("review", review); return body;
}
QJsonObject graph(const QJsonObject &m, const QString &nodeId = "execution_approval",
                  QJsonValue action = QJsonValue::Undefined)
{
    const QString type = nodeId == "execution_approval" ? "human_gate" : "agent";
    QJsonObject node{{"node_id", nodeId}, {"node_type", type},
        {"status", m.value("status")}, {"attempt", 1}, {"result", QJsonValue::Null}};
    node.insert("pending_action", action);
    QJsonObject definition{{"node_id", nodeId}, {"node_type", type},
        {"handler", nodeId}, {"dependencies", QJsonArray{}}, {"agent_id", QJsonValue::Null},
        {"agent_definition_hash", QJsonValue::Null}, {"settings", QJsonObject{}}};
    return {{"task_id", m.value("task_id")}, {"graph_id", m.value("graph_id")}, {"graph_version", 1},
        {"definition_hash", QString(64, 'a')}, {"status", m.value("status")}, {"current_revision", m.value("current_revision")},
        {"nodes", QJsonArray{node}}, {"definition", QJsonObject{{"graph_id", m.value("graph_id")}, {"version", 1},
        {"nodes", QJsonArray{definition}}, {"edges", QJsonArray{}}}}};
}
QJsonObject conflict(const QString &code = "mission_revision_conflict")
{ return {{"error", QJsonObject{{"code", code}, {"message", "Changed"}, {"details", QJsonArray{}}, {"task_id", QJsonValue::Null}}}}; }
QJsonObject sourcePreview(const QString &token)
{
    return {{"preview_token", token}, {"base_commit", QString(40, 'a')}, {"source_head", QString(40, 'a')},
        {"baseline_paths", QJsonArray{"main.cpp"}}, {"changed_files", QJsonArray{"main.cpp"}},
        {"patch", "selected patch"}, {"build", QJsonObject{{"source", "preset"}}}};
}
QByteArray missionFrame(qint64 rev, const QString &id = A)
{
    const auto cursor = id + ':' + QString::number(rev);
    QJsonObject body{{"event_id", cursor}, {"task_id", id}, {"task_revision", rev},
        {"timestamp", "2026-10-27T08:00:01Z"}, {"event_type", "node.completed"}, {"node_id", "execution_approval"},
        {"actor", "user"}, {"data", QJsonObject{}}};
    return "id: " + cursor.toUtf8() + "\nevent: node.completed\ndata: " + QJsonDocument(body).toJson(QJsonDocument::Compact) + "\n\n";
}
struct Fixture {
    Source source;
    QJsonObject current = mission();
    std::function<bool(const Request &)> intercept;
    QList<Request> streams;
    QStringList discardedPreviews;
    int reads = 0;
    Fixture() {
        source.handle = [this](const Request &r) {
            if (intercept && intercept(r)) return;
            const auto task = current.value("task_id");
            if (r.path.startsWith("/api/v2/missions?")) Source::json(r, {{"items", QJsonArray{current}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
            else if (r.method == "DELETE" && r.path.startsWith("/api/v2/missions/previews/")) {
                discardedPreviews.append(QString::fromUtf8(r.path.sliced(r.path.lastIndexOf('/') + 1)));
                Source::json(r, {{"discarded", true}});
            }
            else if (r.path.endsWith("/events")) { streams.append(r); Source::stream(r, ": ready\n\n", false); }
            else if (r.path.endsWith("/graph")) Source::json(r, graph(current));
            else if (r.path.contains("/changes?")) Source::json(r, taskChanges(task.toString()));
            else if (r.path.endsWith("/artifacts")) Source::json(r, {{"task_id", task}, {"items", QJsonArray{}}});
            else if (r.path.endsWith("/diff")) Source::json(r, {{"task_id", task}, {"patch", ""}, {"change_sets", QJsonArray{}}});
            else if (r.path.endsWith("/validation")) Source::json(r, {{"task_id", task}, {"items", QJsonArray{}}, {"latest", QJsonValue::Null}});
            else if (r.method == "GET") { ++reads; Source::json(r, current); }
            else Source::json(r, current, 202);
        };
    }
    int posts(const QByteArray &suffix) const {
        int count = 0; for (const auto &r : source.requests) if (r.method == "POST" && r.path.endsWith(suffix)) ++count; return count;
    }
};
}

class MissionControllerTests : public QObject {
    Q_OBJECT
private slots:
    void initTestCase() { QVERIFY(MissionProtocol::validMission(mission())); QVERIFY(MissionProtocol::validGraph(graph(mission()))); }
    void skillRecommendationsDebounceAndIgnoreSupersededReplies()
    {
        Fixture f;
        QList<Request> held;
        f.intercept = [&](const Request &r) {
            if (r.path != "/api/v2/skills/recommendations") return false;
            held.append(r);
            return true;
        };
        MissionController c;
        c.setBaseUrl(f.source.url());
        for (const auto &text : {"a", "ab", "abc"})
            c.updateSkillContext(text, "auto", "D:/repo", {});
        QTRY_COMPARE(held.size(), 1);
        QCOMPARE(held[0].body, (QJsonObject{{"description", "abc"}, {"task_type", "auto"}}));
        c.updateSkillContext("new", "bug_fix", "D:/repo", {"Qt"});
        QTRY_COMPARE(held.size(), 2);
        QCOMPARE(held[1].body, (QJsonObject{{"description", "new"}, {"task_type", "bug_fix"}, {"project_tags", QJsonArray{"Qt"}}}));
        const auto latest = protocolExample("skill_recommendations_response");
        auto stale = latest.value("recommendations").toArray().first().toObject();
        stale.insert("name", "stale result");
        QSignalSpy changes(&c, &MissionController::skillRecommendationsChanged);
        Source::json(held[1], latest);
        Source::json(held[0], {{"recommendations", QJsonArray{stale}}});
        QTRY_VERIFY(!c.recommendationsLoading());
        QTest::qWait(80);
        QCOMPARE(changes.size(), 1);
        QCOMPARE(c.skillRecommendations(), latest.value("recommendations").toArray().toVariantList());
        QVERIFY(c.selectedSkillIds().isEmpty());
        const auto id = stale.value("skill_id").toString();
        c.setSkillSelected(id, true);
        QCOMPARE(c.selectedSkillIds(), QStringList{id});
        QCOMPARE(changes.size(), 1);
        c.updateSkillContext("new", "bug_fix", "D:/other", {"Qt"});
        QVERIFY(c.selectedSkillIds().isEmpty());
        QVERIFY(c.skillRecommendations().isEmpty());
        QTRY_COMPARE(held.size(), 3);
        QCOMPARE(held[2].body, held[1].body); // Repository identity stays local.

        Fixture other;
        c.setBaseUrl(other.source.url());
        Source::json(held[2], latest);
        QTRY_VERIFY(c.historyLoaded());
        QVERIFY(c.skillRecommendations().isEmpty());
        QVERIFY(!c.recommendationsLoading());
        QCOMPARE(other.posts("/skills/recommendations"), 0);
    }
    void checkedSkillsUseExactIdentitiesAndRejectionRequiresExplicitResubmission_data()
    {
        QTest::addColumn<QString>("code");
        QTest::addColumn<int>("status");
        QTest::addColumn<bool>("refreshChoices");
        QTest::newRow("superseded-version") << QString("skill_selection_changed") << 409 << true;
        QTest::newRow("older-create-schema") << QString("invalid_request") << 422 << true;
        QTest::newRow("local-route-required") << QString("skill_route_denied") << 403 << false;
        QTest::newRow("input-budget") << QString("skill_budget_exceeded") << 422 << false;
    }
    void checkedSkillsUseExactIdentitiesAndRejectionRequiresExplicitResubmission()
    {
        QFETCH(QString, code);
        QFETCH(int, status);
        QFETCH(bool, refreshChoices);
        Fixture f;
        const auto exact = protocolExample("mission_skills_response").value("selected_skills").toArray();
        auto first = protocolExample("skill_recommendations_response").value("recommendations").toArray().first().toObject();
        auto second = first;
        const auto secondIdentity = exact[1].toObject();
        for (auto it = secondIdentity.begin(); it != secondIdentity.end(); ++it)
            second.insert(it.key(), it.value());
        auto third = first;
        third.insert("skill_id", "third");
        const QJsonObject offered{{"recommendations", QJsonArray{first, second, third}}};
        const QString token(64, 'a');
        const QString nextToken(64, 'b');
        const QVariantMap baseline{{"repository_path", "D:/repo"}, {"baseline_paths", QStringList{"main.cpp"}}};
        const auto preview = sourcePreview(token);
        QList<QJsonObject> creations;
        f.intercept = [&](const Request &r) {
            if (r.path == "/api/v2/missions/preview")
                Source::json(r, sourcePreview(f.posts("/missions/preview") == 1 ? token : nextToken));
            else if (r.path == "/api/v2/skills/recommendations") {
                const bool firstDisabled = !creations.isEmpty() && code == "skill_selection_changed";
                Source::json(r, firstDisabled ? QJsonObject{{"recommendations", QJsonArray{second, third}}} : offered);
            }
            else if (r.method == "POST" && r.path == "/api/v2/missions") {
                creations.append(r.body);
                if (creations.size() == 1) Source::json(r, conflict(code), status);
                else Source::json(r, f.current, 202);
            } else return false;
            return true;
        };
        MissionController c;
        c.setBaseUrl(f.source.url());
        c.previewCreation(baseline);
        c.updateSkillContext("worker", "bug_fix", "D:/repo", {});
        QTRY_VERIFY(c.creationReady());
        QTRY_COMPARE(c.skillRecommendations().size(), 3);
        c.setSkillSelected(first.value("skill_id").toString(), true);
        c.setSkillSelected(second.value("skill_id").toString(), true);
        c.setSkillSelected("third", true);
        QCOMPARE(c.selectedSkillIds().size(), 2);
        QCOMPARE(c.creationPreview(), preview.toVariantMap());
        QVERIFY(c.creationReady());
        QCOMPARE(f.posts("/missions/preview"), 1);
        QVariantMap draft = baseline;
        draft.insert({{"request", "worker"}, {"task_type", "bug_fix"}, {"preview_token", token}, {"baseline_confirmed", true}});
        c.createMission(draft);
        QTRY_VERIFY(!c.creationError().isEmpty());
        QCOMPARE(creations.size(), 1);
        auto expected = QJsonObject::fromVariantMap(draft);
        expected.insert("selected_skills", exact);
        QCOMPARE(creations[0], expected);
        if (refreshChoices) {
            QVERIFY(c.selectedSkillIds().isEmpty());
            QTRY_COMPARE(f.posts("/skills/recommendations"), 2);
        } else {
            QCOMPARE(c.selectedSkillIds().size(), 2);
            QCOMPARE(f.posts("/skills/recommendations"), 1);
            c.setSkillSelected(second.value("skill_id").toString(), false);
        }
        QTRY_VERIFY(!c.recommendationsLoading());
        QCOMPARE(creations.size(), 1);
        if (code == "skill_selection_changed") {
            QVERIFY(!c.creationReady());
            QVERIFY(!c.creationPreview().contains("preview_token"));
            QVERIFY(c.creationError().contains(QStringLiteral("预览")));
            QTRY_COMPARE(f.discardedPreviews, QStringList{token});
            c.createMission(draft);
            QVERIFY(!c.busy());
            c.previewCreation(baseline);
            QTRY_VERIFY(c.creationReady());
            QCOMPARE(c.creationPreview(), sourcePreview(nextToken).toVariantMap());
            QCOMPARE(creations.size(), 1);
            draft.insert("preview_token", nextToken);
            c.setSkillSelected(second.value("skill_id").toString(), true);
        } else {
            QVERIFY(c.creationReady());
            QCOMPARE(c.creationPreview(), preview.toVariantMap());
            QVERIFY(f.discardedPreviews.isEmpty());
        }
        c.createMission(draft);
        QTRY_COMPARE(creations.size(), 2);
        auto retry = QJsonObject::fromVariantMap(draft);
        if (!refreshChoices) retry.insert("selected_skills", QJsonArray{exact.first()});
        if (code == "skill_selection_changed") retry.insert("selected_skills", QJsonArray{exact[1]});
        QCOMPARE(creations[1], retry);
        QTRY_COMPARE(c.taskId(), A);
        QCOMPARE(f.posts("/missions"), 2);
        QCOMPARE(f.posts("/missions/preview"), code == "skill_selection_changed" ? 2 : 1);
    }
    void lateCreateReplyOnlyAffectsSubmittedPreview_data()
    {
        QTest::addColumn<QString>("change");
        QTest::addColumn<bool>("created");
        QTest::newRow("new-preview-same-draft") << QString("preview") << false;
        QTest::newRow("new-description-same-preview") << QString("description") << false;
        QTest::newRow("new-backend-same-token") << QString("backend") << false;
        QTest::newRow("success-after-new-preview") << QString("preview") << true;
    }
    void lateCreateReplyOnlyAffectsSubmittedPreview()
    {
        QFETCH(QString, change);
        QFETCH(bool, created);
        Fixture original, other;
        Request held;
        const QString submittedToken(64, 'a');
        const QString nextToken(64, 'b');
        const auto offered = protocolExample("skill_recommendations_response");
        const QString skill = offered.value("recommendations").toArray().first().toObject().value("skill_id").toString();
        const auto intercept = [&](const Request &r) {
            if (r.path == "/api/v2/missions/preview") {
                const bool newPreview = change == "preview" && held.socket;
                Source::json(r, sourcePreview(newPreview ? nextToken : submittedToken));
            } else if (r.path == "/api/v2/skills/recommendations") Source::json(r, offered);
            else if (r.method == "POST" && r.path == "/api/v2/missions") held = r;
            else return false;
            return true;
        };
        original.intercept = intercept;
        other.intercept = intercept;
        MissionController c;
        c.setBaseUrl(original.source.url());
        const QVariantMap baseline{{"repository_path", "D:/repo"}, {"baseline_paths", QStringList{"main.cpp"}}};
        c.previewCreation(baseline);
        c.updateSkillContext("worker", "bug_fix", "D:/repo", {});
        QTRY_VERIFY(c.creationReady());
        QTRY_VERIFY(!c.skillRecommendations().isEmpty());
        c.setSkillSelected(skill, true);
        QVariantMap draft = baseline;
        draft.insert({{"request", "worker"}, {"task_type", "bug_fix"}, {"preview_token", submittedToken}, {"baseline_confirmed", true}});
        c.createMission(draft);
        QTRY_VERIFY(held.socket);
        QVERIFY(held.body.contains("selected_skills"));

        if (change == "backend") c.setBaseUrl(other.source.url());
        if (change != "preview") {
            c.updateSkillContext("new request", "bug_fix", "D:/repo", {});
            QTRY_VERIFY(!c.skillRecommendations().isEmpty());
            c.setSkillSelected(skill, true);
        }
        if (change != "description") {
            c.previewCreation(baseline);
            QTRY_VERIFY(c.creationReady());
        }
        QSignalSpy createdSignals(&c, &MissionController::missionCreated);
        if (created) {
            original.current = mission(B);
            Source::json(held, original.current, 202);
            QTRY_COMPARE(c.missions()->get(0).value("taskId").toString(), B);
        } else Source::json(held, conflict("skill_selection_changed"), 409);
        QTRY_VERIFY(!c.busy());
        if (change == "backend") QVERIFY(original.discardedPreviews.isEmpty());
        else QTRY_COMPARE(original.discardedPreviews, QStringList{submittedToken});
        QVERIFY(other.discardedPreviews.isEmpty());
        QVERIFY(c.creationError().isEmpty());
        QVERIFY(c.error().isEmpty());
        QVERIFY(c.taskId().isEmpty());
        QCOMPARE(createdSignals.size(), 0);
        QCOMPARE(c.selectedSkillIds(), QStringList{skill});
        QVERIFY(!c.recommendationsLoading());
        if (change == "description") {
            QVERIFY(!c.creationReady());
            QVERIFY(!c.creationPreview().contains("preview_token"));
        } else {
            QVERIFY(c.creationReady());
            QCOMPARE(c.creationPreview(), sourcePreview(change == "backend" ? submittedToken : nextToken).toVariantMap());
        }
        QCOMPARE(original.posts("/missions"), 1);
        QCOMPARE(other.posts("/missions"), 0);
    }
    void backendSwitchDetachesPreviewAndEventStream_data()
    {
        QTest::addColumn<bool>("selectNext");
        QTest::newRow("clear-selection") << false;
        QTest::newRow("select-during-notification") << true;
    }
    void backendSwitchDetachesPreviewAndEventStream()
    {
        QFETCH(bool, selectNext);
        Fixture original, next;
        next.current = mission(B);
        Request preview;
        original.intercept = [&](const Request &r) {
            if (r.path != "/api/v2/missions/preview") return false;
            preview = r;
            return true;
        };
        MissionController c;
        c.setBaseUrl(original.source.url());
        c.selectMission(A);
        QTRY_VERIFY(c.synchronized() && !original.streams.isEmpty());
        c.previewCreation({{"repository_path", "D:/repo"}});
        QTRY_VERIFY(preview.socket);
        const auto previousRequests = original.source.requests.size();

        if (selectNext) {
            connect(&c, &MissionController::missionChanged, &c, [&] {
                if (c.taskId().isEmpty()) c.selectMission(B);
            }, Qt::SingleShotConnection);
        }
        c.setBaseUrl(next.source.url());
        QCOMPARE(c.taskId(), selectNext ? B : QString{});
        QVERIFY(!c.previewLoading() && !c.creationReady());
        QVERIFY(c.creationPreview().isEmpty());
        QTRY_VERIFY(!preview.socket && !original.streams.first().socket);
        QTRY_VERIFY(c.historyLoaded());
        if (selectNext) QTRY_VERIFY(c.synchronized() && !next.streams.isEmpty());
        QCOMPARE(c.missions()->count(), 1);
        QCOMPARE(c.missions()->get(0).value("taskId").toString(), B);
        QCOMPARE(original.source.requests.size(), previousRequests);
    }
    void unavailableRecommendationRouteAllowsPlainCreation()
    {
        Fixture f;
        f.intercept = [&](const Request &r) {
            if (r.path != "/api/v2/skills/recommendations") return false;
            Source::json(r, {{"detail", "Not Found"}}, 404);
            return true;
        };
        MissionController c;
        c.setBaseUrl(f.source.url());
        c.updateSkillContext("worker", "auto", "D:/repo", {});
        QTRY_VERIFY(!c.recommendationError().isEmpty());
        QVERIFY(c.creationError().isEmpty());
        QVERIFY(c.error().isEmpty());
        const QVariantMap draft{{"request", "worker"}, {"repository_path", "D:/repo"}};
        c.createMission(draft);
        QTRY_COMPARE(c.taskId(), A);
        QCOMPARE(f.posts("/missions"), 1);
        for (const auto &r : f.source.requests)
            if (r.method == "POST" && r.path == "/api/v2/missions") QCOMPARE(r.body, QJsonObject::fromVariantMap(draft));
    }
    void frozenSkillUsageLoadsOnlyOnDemandAndFollowsTaskIdentity()
    {
        Fixture f;
        QList<Request> held;
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/skills")) return false;
            held.append(r);
            return true;
        };
        MissionController c;
        c.setBaseUrl(f.source.url());
        c.selectMission(A);
        QTRY_VERIFY(c.synchronized());
        QCOMPARE(held.size(), 0);
        c.loadMissionSkills();
        c.loadMissionSkills();
        QTRY_COMPARE(held.size(), 1);
        f.current = mission(B, 12, "succeeded");
        c.selectMission(B);
        QVERIFY(c.missionSkills().isEmpty());
        c.loadMissionSkills();
        QTRY_COMPARE(held.size(), 2);
        auto latest = protocolExample("mission_skills_response");
        latest.insert("task_id", B);
        Source::json(held[1], latest);
        Source::json(held[0], protocolExample("mission_skills_empty_response"));
        QTRY_COMPARE(c.missionSkills(), latest.toVariantMap());
        c.refresh();
        QTRY_VERIFY(c.synchronized());
        QCOMPARE(held.size(), 2);
        c.loadMissionSkills();
        QTRY_COMPARE(held.size(), 3);
        Source::json(held[2], conflict("skill_snapshot_invalid"), 409);
        QTRY_VERIFY(!c.missionSkillsError().isEmpty());
        QVERIFY(c.error().isEmpty());
    }
    void changedDraftCannotSubmitAnEarlierBaseline()
    {
        Fixture f;
        const QString token(64, 'b');
        QJsonObject previewInputs;
        f.intercept = [&](const Request &r) {
            if (r.path != "/api/v2/missions/preview") return false;
            previewInputs = r.body;
            Source::json(r, sourcePreview(token));
            return true;
        };
        MissionController controller;
        controller.setBaseUrl(f.source.url());
        QVariantMap form{{"repositoryPath", "D:/repo"}, {"request", "repair"}, {"buildPreset", "release"},
                         {"baselinePaths", QStringList{"main.cpp"}}, {"baselineConfirmed", true}};
        controller.previewDraft(form);
        QTRY_VERIFY(controller.creationReady());
        const QJsonObject expected{{"repository_path", "D:/repo"}, {"base_ref", "HEAD"}, {"build_preset", "release"},
                                   {"baseline_paths", QJsonArray{"main.cpp"}}};
        QCOMPARE(previewInputs, expected);

        form.insert("buildPreset", "debug");
        controller.submitDraft(form);
        QVERIFY(!controller.creationReady());
        QVERIFY(!controller.busy());
        QVERIFY(controller.creationError().contains(QStringLiteral("重新预览")));
        QTRY_COMPARE(f.discardedPreviews, QStringList{token});
        QCOMPARE(f.posts("/missions"), 0);
    }
    void droppedCreateResponseCanBeRetriedWithTheSameConfirmation()
    {
        Fixture fixture;
        const QString token(64, 'd');
        QList<QJsonObject> creations;
        fixture.intercept = [&](const Request &request) {
            if (request.path == "/api/v2/missions/preview") {
                auto preview = sourcePreview(token);
                preview["base_commit"] = ""; preview["source_head"] = "";
                preview["initialization"] = QJsonObject{{"kind", "directory"}, {"original_branch", QJsonValue::Null},
                    {"target_path", "D:/new"}, {"preserved_files", QJsonArray{}}, {"operations", QJsonArray{"git_init", "empty_commit"}}};
                Source::json(request, preview);
                return true;
            }
            if (request.method != "POST" || request.path != "/api/v2/missions") return false;
            creations.append(request.body);
            if (creations.size() == 1) request.socket->disconnectFromHost();
            else Source::json(request, fixture.current, 202);
            return true;
        };
        MissionController controller;
        controller.setBaseUrl(fixture.source.url());
        const QVariantMap form{{"repositoryPath", "D:/new"}, {"request", "create calculator"}, {"initializationConfirmed", true}};
        controller.previewDraft(form);
        QTRY_VERIFY(controller.creationReady());
        controller.submitDraft(form);
        QTRY_VERIFY(!controller.busy() && !controller.creationError().isEmpty());
        QCOMPARE(creations.size(), 1);
        QVERIFY(controller.creationReady());
        QCOMPARE(controller.creationPreview().value("preview_token").toString(), token);
        controller.submitDraft(form);
        QTRY_COMPARE(controller.taskId(), A);
        QCOMPARE(creations.size(), 2);
        QCOMPARE(creations.first(), creations.last());
        QCOMPARE(creations.first().value("initialization_confirmed"), QJsonValue(true));
    }
    void creationPreviewInvalidationDisposesLateResultsAndRequiresReconfirmation_data()
    {
        QTest::addColumn<QString>("conflictCode");
        QTest::newRow("source-changed") << QString("baseline_changed");
        QTest::newRow("build-selection-changed") << QString("build_selection_changed");
    }
    void creationPreviewInvalidationDisposesLateResultsAndRequiresReconfirmation()
    {
        QFETCH(QString, conflictCode);
        Fixture f; QList<Request> previews;
        f.intercept=[&](const Request &request) {
            if(request.path == "/api/v2/missions/preview") { previews.append(request); return true; }
            if(request.method == "POST" && request.path == "/api/v2/missions") {
                Source::json(request, conflict(conflictCode), 409); return true;
            }
            return false;
        };
        MissionController c; c.setBaseUrl(f.source.url());
        c.selectMission(A); QTRY_VERIFY(c.synchronized());
        c.previewCreation({{"repository_path", "D:/fixture"}}); QTRY_COMPARE(previews.size(), 1);
        c.invalidateCreationPreview(true); c.previewCreation({{"repository_path", "D:/other"}}); QTRY_COMPARE(previews.size(), 2);
        Source::json(previews[0], sourcePreview(QString(64,'b'))); QTRY_VERIFY(f.discardedPreviews.contains(QString(64,'b')));
        QVERIFY(!c.creationReady()); QVERIFY(c.previewLoading());
        Source::json(previews[1], sourcePreview(QString(64,'c'))); QTRY_VERIFY(c.creationReady());
        QCOMPARE(c.taskId(), A); QVERIFY(c.synchronized());
        c.invalidateCreationPreview(); QVERIFY(!c.creationReady()); QTRY_VERIFY(f.discardedPreviews.contains(QString(64,'c')));
        QCOMPARE(c.creationPreview().value("changed_files").toStringList(), QStringList{"main.cpp"});
        c.previewCreation({{"repository_path", "D:/other"}}); QTRY_COMPARE(previews.size(), 3);
        Source::json(previews[2], sourcePreview(QString(64,'d'))); QTRY_VERIFY(c.creationReady());
        c.createMission({{"repository_path", "D:/other"}, {"request", "fixture"}, {"preview_token", QString(64,'d')},
            {"baseline_paths", QJsonArray{"main.cpp"}.toVariantList()}, {"baseline_confirmed", true}});
        QTRY_VERIFY(!c.creationError().isEmpty()); QVERIFY(!c.creationReady()); QVERIFY(!c.busy());
        QVERIFY(!c.creationPreview().contains("preview_token"));
    }
    void historyDiscoverySurvivesClientRestartWithoutResuming()
    {
        Fixture f; f.current = mission(A, 8, "interrupted"); f.current.insert("recovery_required", true);
        {
            MissionController first; first.setBaseUrl(f.source.url());
            QTRY_VERIFY(first.historyLoaded()); QCOMPARE(first.missions()->count(), 1);
            first.selectMission(A); QTRY_VERIFY(first.synchronized());
        }
        MissionController restarted; restarted.setBaseUrl(f.source.url());
        QTRY_VERIFY(restarted.historyLoaded()); QCOMPARE(restarted.missions()->get(0).value("taskId").toString(), A);
        QVERIFY(restarted.taskId().isEmpty()); restarted.selectMission(A); QTRY_VERIFY(restarted.synchronized());
        QCOMPARE(restarted.status(), "interrupted"); QVERIFY(restarted.recovery().isEmpty());
        for (const auto &request : f.source.requests) QCOMPARE(request.method, "GET");
    }
    void historyPaginationFiltersAndRefreshDiscardLatePages()
    {
        Fixture f; QList<Request> held; bool hold = false;
        f.intercept = [&](const Request &r) {
            if (!r.path.startsWith("/api/v2/missions?")) return false;
            if (hold) { held.append(r); return true; }
            const QUrlQuery query(QUrl::fromEncoded(r.path));
            if (query.queryItemValue("status") == "failed") {
                Source::json(r, {{"items", QJsonArray{mission(B, 9, "failed")}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
            } else if (!query.queryItemValue("before").isEmpty()) {
                Source::json(r, {{"items", QJsonArray{mission(B)}}, {"total", 2}, {"next_cursor", QJsonValue::Null}});
            } else Source::json(r, {{"items", QJsonArray{mission()}}, {"total", 2}, {"next_cursor", "stable-page-two"}});
            return true;
        };
        MissionController c; c.setBaseUrl(f.source.url()); QTRY_VERIFY(c.historyLoaded());
        QCOMPARE(c.missions()->count(), 1); QVERIFY(c.historyHasMore());
        c.selectMission(A); QTRY_VERIFY(c.synchronized());
        const auto selectedSnapshot = c.snapshot();
        c.loadMoreMissions(); QTRY_COMPARE(c.missions()->count(), 2); QVERIFY(!c.historyHasMore());
        QCOMPARE(c.taskId(), A); QCOMPARE(c.snapshot(), selectedSnapshot);
        QCOMPARE(c.missions()->get(0).value("taskId").toString(), A); QCOMPARE(c.missions()->get(1).value("taskId").toString(), B);
        c.refreshMissions(); QTRY_COMPARE(c.missions()->count(), 1);
        hold = true; c.loadMoreMissions(); QTRY_COMPARE(held.size(), 1);
        hold = false; c.setStatusFilter("failed"); QTRY_VERIFY(!c.historyLoading());
        QCOMPARE(c.historyTotal(), 1); QCOMPARE(c.missions()->get(0).value("taskId").toString(), B);
        Source::json(held.first(), {{"items", QJsonArray{mission()}}, {"total", 2}, {"next_cursor", QJsonValue::Null}});
        QTest::qWait(50);
        QCOMPARE(c.taskId(), A); QCOMPARE(c.snapshot(), selectedSnapshot); QVERIFY(c.synchronized());
        QCOMPARE(c.missions()->count(), 1); QCOMPARE(c.missions()->get(0).value("taskId").toString(), B);
        c.setRepositoryFilter("D:/Projects/Example"); QTRY_VERIFY(!c.historyLoading());
        const QUrlQuery query(QUrl::fromEncoded(f.source.requests.last().path));
        QCOMPARE(query.queryItemValue("repository_path", QUrl::FullyDecoded), "D:/Projects/Example"); QCOMPARE(query.queryItemValue("status"), "failed");
    }
    void historyErrorsAreIndependentFromSelectedMission()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); QTRY_VERIFY(c.historyLoaded());
        c.selectMission(A); QTRY_VERIFY(c.synchronized());
        f.intercept = [&](const Request &r) {
            if (!r.path.startsWith("/api/v2/missions?")) return false;
            Source::json(r, conflict("mission_internal"), 500); return true;
        };
        c.refreshMissions(); QTRY_VERIFY(!c.historyError().isEmpty());
        QVERIFY(c.error().isEmpty()); QVERIFY(c.synchronized()); QCOMPARE(c.taskId(), A);
        f.intercept = {}; c.refreshMissions(); QTRY_VERIFY(!c.historyLoading()); QVERIFY(c.historyError().isEmpty());
    }
    void historyUsesServerRepositoryIdentityAndNewestObservedRevision()
    {
        Fixture f; f.current = mission(A, 11, "running");
        MissionController c; c.setBaseUrl(f.source.url()); QTRY_VERIFY(c.historyLoaded());
        c.setRepositoryFilter("d:\\projects\\example"); QTRY_VERIFY(!c.historyLoading());
        c.selectMission(A); QTRY_VERIFY(c.synchronized());
        QCOMPARE(c.missions()->count(), 1); // The server accepted the slash/case alias.
        QList<Request> held;
        f.intercept = [&](const Request &r) {
            if (!r.path.startsWith("/api/v2/missions?")) return false;
            held.append(r); return true;
        };
        c.setStatusFilter("running"); QTRY_COMPARE(held.size(), 1); QCOMPARE(c.missions()->count(), 0);
        Source::json(held.first(), {{"items", QJsonArray{mission(A, 8, "running")}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
        QTRY_VERIFY(!c.historyLoading()); QCOMPARE(c.missions()->get(0).value("revision").toLongLong(), 11);
        c.refreshMissions(); QTRY_COMPARE(held.size(), 2);
        f.current = mission(A, 12, "failed"); c.refresh(); QTRY_COMPARE(c.revision(), 12);
        QTRY_COMPARE(held.size(), 3); QCOMPARE(c.missions()->count(), 0);
        Source::json(held[1], {{"items", QJsonArray{mission(A, 8, "running")}}, {"total", 1}, {"next_cursor", QJsonValue::Null}});
        Source::json(held[2], {{"items", QJsonArray{}}, {"total", 0}, {"next_cursor", QJsonValue::Null}});
        QTRY_VERIFY(!c.historyLoading()); QCOMPARE(c.missions()->count(), 0); QCOMPARE(c.historyTotal(), 0);
    }
    void loadsModelsAndApprovesOnlyCurrentFrozenPackage()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url());
        QAbstractItemModelTester tester(c.graph(), QAbstractItemModelTester::FailureReportingMode::QtTest);
        c.selectMission(A); QTRY_VERIFY(c.synchronized()); QCOMPARE(c.revision(), 8); QCOMPARE(c.graph()->count(), 1);
        QCOMPARE(c.missions()->count(), 1); QVERIFY(c.approval()->available());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/approvals")) return false;
            EXPECT_EQ(r.body.value("expected_revision").toInteger(), 8);
            EXPECT_EQ(r.body.value("task_spec_hash").toString(), QString(64, 'a'));
            EXPECT_EQ(r.body.value("plan_hash").toString(), QString(64, 'b'));
            EXPECT_EQ(r.body.value("scope_hash").toString(), QString(64, 'c'));
            f.current = mission(A, 9, "running"); Source::json(r, f.current, 202); return true;
        };
        c.approval()->approve(); c.approval()->approve();
        QTRY_COMPARE(c.revision(), 9); QTRY_VERIFY(c.synchronized());
        QCOMPARE(c.status(), "running"); QCOMPARE(f.posts("/approvals"), 1); QVERIFY(!c.approval()->available());
    }
    void lostApprovalResponseReadsCommittedStateBeforeAllowingAnotherDecision()
    {
        Fixture f;
        MissionController controller;
        controller.setBaseUrl(f.source.url());
        controller.selectMission(A);
        auto *approval = controller.approval();
        QTRY_VERIFY(approval->available());
        Request decision, refreshed;
        f.intercept = [&](const Request &r) {
            if (r.path.endsWith("/approvals")) decision = r;
            else if (r.method == "GET" && r.path == "/api/v2/missions/" + A.toUtf8()) refreshed = r;
            else return false;
            return true;
        };
        const auto review = approval->review();
        approval->decideExecution(A, review, true);
        QVERIFY(approval->busy());
        QTRY_VERIFY(decision.socket);
        QCOMPARE(decision.body.value("decision").toString(), "approved");
        f.current = mission(A, 9, "running");
        decision.socket->abort();
        QTRY_VERIFY(refreshed.socket);
        QVERIFY(!controller.synchronized());
        QVERIFY(!approval->available());
        QCOMPARE(f.posts("/approvals"), 1);

        f.intercept = {};
        Source::json(refreshed, f.current);
        QTRY_VERIFY(controller.synchronized());
        QCOMPARE(controller.revision(), 9);
        QCOMPARE(controller.status(), "running");
        QVERIFY(!approval->available());
        QCOMPARE(f.posts("/approvals"), 1);
    }
    void staleApprovalRefreshesWithoutResubmitting_data()
    {
        QTest::addColumn<QString>("code");
        for (const char *code : {"mission_revision_conflict", "mission_approval_conflict", "approval_stale"}) QTest::newRow(code) << QString(code);
    }
    void scopeDecisionsBindDisplayedProposal_data()
    {
        QTest::addColumn<bool>("approved");
        QTest::newRow("approve") << true;
        QTest::newRow("reject") << false;
    }
    void scopeDecisionsBindDisplayedProposal()
    {
        QFETCH(bool, approved);
        Fixture f; auto scope = protocolExample("mission_scope_expansion_preview");
        const QString nodeId = "edit_source";
        scope["node_id"] = nodeId;
        QFile artifactFile(QString(FORGEPILOT_SOURCE_DIR) + "/client/tests/fixtures/mission_artifacts.json");
        QVERIFY(artifactFile.open(QIODevice::ReadOnly));
        QJsonObject revision;
        for (const auto &item : QJsonDocument::fromJson(artifactFile.readAll()).object().value("items").toArray())
            if (item.toObject().value("artifact_type") == "TaskSpec") revision = item.toObject();
        QVERIFY(!revision.isEmpty());
        revision["task_id"] = A;
        revision["artifact_id"] = scope.value("task_spec_artifact_id");
        revision["producer"] = "orchestrator.v1";
        revision["producer_node"] = "scope_expansion";
        revision["content_sha256"] = scope.value("task_spec_hash");
        f.current = mission(A, 42);
        f.current["recovery_required"] = true;
        QList<Request> decisions;
        int attempt = 1;
        f.intercept = [&](const Request &r) {
            if (r.path.endsWith("/graph")) {
                auto body = graph(f.current, nodeId,
                    scope.value("status") == "pending" ? QJsonValue("scope_expansion") : QJsonValue(QJsonValue::Null));
                auto node = body.value("nodes").toArray().first().toObject();
                node["attempt"] = attempt;
                body["nodes"] = QJsonArray{node};
                Source::json(r, body);
            }
            else if (r.path.endsWith("/artifacts")) Source::json(r, {{"task_id", A}, {"items", QJsonArray{revision}}});
            else if (r.path.endsWith("/scope-expansion")) Source::json(r, scope);
            else if (r.path.endsWith("/approvals")) decisions.append(r);
            else return false;
            return true;
        };
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        auto *approval = c.approval();
        QSignalSpy resumed(approval, &ApprovalController::scopeExpansionApproved);
        QTRY_VERIFY(approval->scopeAvailable()); QVERIFY(!approval->available());
        const auto old = approval->scopeExpansion();
        approval->decideScopeExpansion(old, approved); approval->decideScopeExpansion(old, !approved);
        QTRY_COMPARE(decisions.size(), 1); QVERIFY(c.busy());
        QCOMPARE(decisions[0].body.value("approval_type").toString(), "scope_expansion");
        QCOMPARE(decisions[0].body.value("expected_revision").toInt(), 42);
        QCOMPARE(decisions[0].path, "/api/v2/missions/" + A.toUtf8() + "/approvals");
        for (const auto *key : {"plan_hash", "task_spec_hash", "scope_hash"})
            QCOMPARE(decisions[0].body.value(key), scope.value(key));

        f.current = mission(A, 43); scope.insert("revision", 43);
        Source::json(decisions.first(), conflict(), 409);
        QTRY_COMPARE(c.revision(), 43); QTRY_VERIFY(approval->scopeAvailable());
        QVERIFY(!approval->error().isEmpty()); QCOMPARE(resumed.count(), 0);
        approval->decideScopeExpansion(old, approved); // stale dialog after refresh
        QTRY_VERIFY(approval->scopeAvailable()); QCOMPARE(decisions.size(), 1);
        approval->decideScopeExpansion(approval->scopeExpansion(), approved);
        QTRY_COMPARE(decisions.size(), 2);
        QCOMPARE(decisions[1].body.value("decision").toString(), approved ? "approved" : "rejected");
        QCOMPARE(decisions[1].body.value("expected_revision").toInt(), 43);
        f.current = mission(A, 44, approved ? "running" : "awaiting_human");
        scope.insert("revision", 44); scope.insert("status", approved ? "approved" : "rejected");
        Source::json(decisions.last(), f.current, 202);
        QTRY_COMPARE(c.revision(), 44); QTRY_VERIFY(c.synchronized()); QCOMPARE(c.taskId(), A);
        QCOMPARE(resumed.count(), approved ? 1 : 0); QVERIFY(!approval->scopeAvailable());
        if (!approved) {
            QCOMPARE(approval->scopeExpansion().value("status").toString(), "rejected");
            c.clearSelection(); c.selectMission(A);
            QTRY_VERIFY(c.synchronized());
            QCOMPARE(approval->scopeExpansion(), scope.toVariantMap());
            QVERIFY(!approval->scopeAvailable());
        }
        QVERIFY(!approval->available()); QCOMPARE(f.posts("/approvals"), 2);
        ++attempt;
        f.current = mission(A, 45);
        scope["revision"] = 45;
        c.refresh(); QTRY_COMPARE(c.revision(), 45);
        QVERIFY(approval->scopeExpansion().isEmpty()); QVERIFY(!approval->scopeAvailable());
    }
    void olderProposalCannotAuthorizePausedWriter_data()
    {
        QTest::addColumn<QString>("nodeId"); QTest::addColumn<int>("attempt");
        QTest::newRow("another-writer") << QString("implementer") << 1;
        QTest::newRow("another-attempt") << QString("repair_1") << 2;
    }
    void olderProposalCannotAuthorizePausedWriter()
    {
        QFETCH(QString, nodeId); QFETCH(int, attempt);
        Fixture f; f.current = mission(A, 42);
        auto scope = protocolExample("mission_scope_expansion_preview");
        scope.insert("status", "approved");
        f.intercept = [&](const Request &r) {
            if (r.path.endsWith("/scope-expansion")) Source::json(r, scope);
            else if (r.path.endsWith("/graph")) {
                auto body = graph(f.current, nodeId);
                auto node = body.value("nodes").toArray().first().toObject();
                node.insert("attempt", attempt); body.insert("nodes", QJsonArray{node});
                Source::json(r, body);
            } else return false;
            return true;
        };
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A); QTRY_VERIFY(c.synchronized());
        QVERIFY(c.approval()->scopeExpansion().isEmpty());
        QVERIFY(!c.approval()->scopeAvailable()); QVERIFY(!c.approval()->available());
    }
    void staleApprovalRefreshesWithoutResubmitting()
    {
        QFETCH(QString, code); Fixture f; MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.approval()->available());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/approvals")) return false;
            f.current = mission(A, 9); auto review = f.current.value("review").toObject();
            review.insert("plan_hash", QString(64, 'e')); f.current.insert("review", review);
            Source::json(r, conflict(code), 409); return true;
        };
        c.approval()->approve(); QTRY_COMPARE(c.revision(), 9); QTRY_VERIFY(c.approval()->available());
        QVERIFY(c.approval()->error().contains("旧审批不会自动重试"));
        QCOMPARE(c.approval()->review().value("plan_hash").toString(), QString(64, 'e'));
        QTest::qWait(150); QCOMPARE(f.posts("/approvals"), 1);
    }
    void changedRevisionDuringReadDiscardsEntireBundle()
    {
        Fixture f; bool changed = false;
        f.intercept = [&](const Request &r) {
            if (!changed && r.path.endsWith("/graph")) { changed = true; auto old = graph(f.current); f.current = mission(A, 9, "running"); Source::json(r, old); return true; }
            return false;
        };
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.synchronized()); QCOMPARE(c.revision(), 9); QCOMPARE(c.graph()->revision(), 9);
        QCOMPARE(c.graph()->get(0).value("status").toString(), "running"); QVERIFY(f.reads >= 4);
    }
    void malformedBundlePreservesOldModelsAndBlocksApproval()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A); QTRY_VERIFY(c.synchronized());
        f.current = mission(A, 9, "running");
        f.intercept = [&](const Request &r) { if (!r.path.endsWith("/graph")) return false; Source::json(r, {{"task_id", A}}); return true; };
        c.refresh(); QTRY_VERIFY(!c.error().isEmpty()); QVERIFY(!c.synchronized()); QVERIFY(!c.approval()->available());
        QCOMPARE(c.revision(), 8); QCOMPARE(c.graph()->revision(), 8);
    }
    void duplicateEventsAndGapRecoverThroughSnapshot()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); QSignalSpy events(&c, &MissionController::eventReceived);
        c.selectMission(A); QTRY_COMPARE(f.streams.size(), 1);
        f.current = mission(A, 9, "running"); f.streams.last().socket->write(missionFrame(9) + missionFrame(9) + missionFrame(8));
        QTRY_COMPARE(c.revision(), 9); QCOMPARE(events.count(), 1);
        f.current = mission(A, 11, "succeeded"); f.streams.last().socket->write(missionFrame(11));
        QTRY_COMPARE_WITH_TIMEOUT(c.revision(), 11, 5000); QTRY_VERIFY(c.synchronized());
        QCOMPARE(events.count(), 1); QCOMPARE(c.status(), "succeeded"); QCOMPARE(c.graph()->revision(), 11);
    }
    void disconnectRefreshesThenResumesAtSnapshotCursor_data()
    {
        QTest::addColumn<bool>("businessError");
        QTest::newRow("clears-connection-warning") << false;
        QTest::newRow("retains-later-business-error") << true;
    }
    void disconnectRefreshesThenResumesAtSnapshotCursor()
    {
        QFETCH(bool, businessError);
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A); QTRY_COMPARE(f.streams.size(), 1);
        // Complete an existing read bundle before the reconnect timer can request
        // another refresh. This used to leave the connection warning stuck forever.
        Request held;
        f.intercept = [&](const Request &r) {
            if (r.path.endsWith("/graph")) { held = r; return true; }
            if (r.path.endsWith("/artifacts/" + B.toUtf8())) { Source::json(r, conflict("unknown_artifact"), 404); return true; }
            return false;
        };
        f.current = mission(A, 10, "running"); c.refresh(); QTRY_VERIFY(held.socket);
        f.streams.last().socket->disconnectFromHost();
        QTRY_COMPARE(c.connectionState(), "recovering"); QVERIFY(!c.error().isEmpty());
        QString expectedError;
        if (businessError) {
            c.loadArtifact(B); expectedError = MissionProtocol::errorMessage("unknown_artifact", 404);
            QTRY_COMPARE(c.error(), expectedError);
        }
        f.intercept = {}; Source::json(held, graph(f.current));
        QTRY_COMPARE_WITH_TIMEOUT(f.streams.size(), 2, 5000);
        QCOMPARE(c.revision(), 10); QVERIFY(f.streams.last().headers.toLower().contains("last-event-id: " + A.toUtf8() + ":10"));
        QVERIFY(c.synchronized()); QCOMPARE(c.error(), expectedError);
    }
    void selectionCancelsOldReadsAndDestructionCancelsMutations()
    {
        Fixture f; QList<Request> held;
        f.intercept = [&](const Request &r) {
            if (r.path.contains(A.toUtf8()) && r.path.endsWith("/graph")) { held.append(r); return true; }
            return false;
        };
        auto *c = new MissionController; c->setBaseUrl(f.source.url()); c->selectMission(A); QTRY_COMPARE(held.size(), 1);
        f.current = mission(B); c->selectMission(B); QTRY_VERIFY(c->synchronized());
        Source::json(held.first(), graph(mission())); QTest::qWait(50);
        QCOMPARE(c->taskId(), B); QCOMPARE(c->graph()->taskId(), B);
        f.intercept = [&](const Request &r) { if (r.path.endsWith("/approvals")) { held.append(r); return true; } return false; };
        c->approval()->approve(); QTRY_COMPARE(held.size(), 2); QPointer<MissionController> guard(c); delete c; QVERIFY(!guard);
        QTRY_VERIFY(!held.last().socket || held.last().socket->state() == QAbstractSocket::UnconnectedState);
        Source::json(held.last(), mission(B, 9, "running"), 202); QTest::qWait(50); QCOMPARE(f.posts("/approvals"), 1);
    }
    void readCancellationLeavesApprovalInFlight_data()
    {
        QTest::addColumn<QString>("change");
        QTest::newRow("filter") << QString("filter");
        QTest::newRow("selection") << QString("selection");
        QTest::newRow("backend-same-task-id") << QString("backend");
    }
    void readCancellationLeavesApprovalInFlight()
    {
        QFETCH(QString, change);
        Fixture original, next;
        MissionController c;
        c.setBaseUrl(original.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.approval()->available() && c.historyLoaded());

        Request approval, read;
        original.intercept = [&](const Request &r) {
            if (r.path.endsWith("/approvals")) approval = r;
            else if (!read.socket && (change == "filter"
                     ? r.path.startsWith("/api/v2/missions?") : r.path.endsWith("/graph"))) read = r;
            else return false;
            return true;
        };
        c.approval()->approve(); QTRY_VERIFY(approval.socket);
        if (change == "filter") c.refreshMissions();
        else c.refresh();
        QTRY_VERIFY(read.socket);

        original.intercept = {};
        if (change == "filter") c.setRepositoryFilter("D:/repo");
        else if (change == "selection") { original.current = mission(B, 12); c.selectMission(B); }
        else { next.current = mission(A, 15); c.setBaseUrl(next.source.url()); c.selectMission(A); }
        QTRY_VERIFY(!read.socket || read.socket->state() == QAbstractSocket::UnconnectedState);
        QTRY_VERIFY(c.synchronized() && !c.historyLoading());
        QVERIFY(approval.socket); QCOMPARE(approval.socket->state(), QAbstractSocket::ConnectedState);
        const auto result = mission(A, 9, "running");
        if (change == "filter") original.current = result;
        Source::json(approval, result, 202);
        if (change == "filter") QTRY_COMPARE(c.revision(), 9);
        else {
            QTest::qWait(50);
            QCOMPARE(c.snapshot(), (change == "selection" ? original.current : next.current).toVariantMap());
        }
        QCOMPARE(original.posts("/approvals"), 1); QCOMPARE(original.posts("/cancel"), 0);
        QCOMPARE(next.posts("/approvals"), 0); QCOMPARE(next.posts("/cancel"), 0);
    }
    void uncertainCancellationRefreshesAndDoesNotRetry()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A); QTRY_VERIFY(c.synchronized());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/cancel")) return false;
            EXPECT_EQ(r.body.value("expected_revision").toInteger(), 8);
            f.current = mission(A, 9, "cancelled"); Source::json(r, conflict("mission_internal"), 500); return true;
        };
        c.cancel(); c.cancel(); QTRY_COMPARE(c.status(), "cancelled"); QTRY_VERIFY(c.synchronized());
        QTest::qWait(100); QCOMPARE(f.posts("/cancel"), 1); QVERIFY(!c.busy());
    }
    void mutationDiscardsAnAlreadyPendingSnapshotFence()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.synchronized());
        Request mutation, fence; int reads = 0;
        f.intercept = [&](const Request &r) {
            if (r.path.endsWith("/cancel")) { mutation = r; return true; }
            if (r.path.endsWith(A.toUtf8()) && ++reads == 2) { fence = r; return true; }
            return false;
        };
        c.cancel(); QTRY_VERIFY(mutation.socket);
        c.refresh(); QTRY_VERIFY(fence.socket);
        f.current = mission(A, 9, "cancelled");
        Source::json(mutation, f.current);
        QTRY_COMPARE(c.revision(), 9); QTRY_VERIFY(c.synchronized());
        Source::json(fence, mission()); QTest::qWait(100);
        QCOMPARE(c.revision(), 9); QCOMPARE(c.graph()->revision(), 9);
        QCOMPARE(c.status(), "cancelled"); QCOMPARE(f.posts("/cancel"), 1);
    }
    void snapshotFailureSignalCanDeleteControllerAndCancelReadRetry()
    {
        Fixture f;
        f.intercept = [](const Request &r) {
            if (!r.path.endsWith("/graph")) return false;
            Source::json(r, conflict("mission_internal"), 500); return true;
        };
        QPointer<MissionController> c = new MissionController; c->setBaseUrl(f.source.url());
        connect(c, &MissionController::errorChanged, this, [c] { if (c && !c->error().isEmpty()) delete c.data(); });
        c->selectMission(A); QTRY_VERIFY(c.isNull());
        const auto reads = f.reads; QTest::qWait(400); QCOMPARE(f.reads, reads);
    }
    void deliveryRequiresExplicitCurrentPreviewAndNeverRetriesStaleToken()
    {
        Fixture f; f.current = mission(A, 8, "succeeded"); MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.synchronized() && c.delivery()->candidateValidated()); QVERIFY(!c.delivery()->canConfirm());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/delivery")) return false;
            if (!r.body.contains("token")) Source::json(r, {{"mission", f.current}, {"delivery", QJsonObject{{"task_id", A}, {"token", QString(64, 'f')}}}});
            else { EXPECT_EQ(r.body.value("expected_revision").toInteger(), 8); EXPECT_EQ(r.body.value("token").toString(), QString(64, 'f'));
                f.current = mission(A, 9, "succeeded"); Source::json(r, conflict("delivery_changed"), 409); }
            return true;
        };
        c.delivery()->prepare("patch"); QTRY_VERIFY(c.delivery()->canConfirm()); QCOMPARE(f.posts("/delivery"), 1);
        c.delivery()->confirm(); QTRY_COMPARE(c.revision(), 9); QTRY_VERIFY(c.synchronized());
        QVERIFY(!c.delivery()->canConfirm()); c.delivery()->confirm(); QTest::qWait(100); QCOMPARE(f.posts("/delivery"), 2);
    }
    void recoveryUsesCurrentRevisionAndRequiresExplicitConfirmation()
    {
        Fixture f; f.current = mission(A, 8, "interrupted"); MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.synchronized());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/resume")) return false;
            if (!r.body.contains("recovery_token")) {
                f.current = mission(A, 9, "interrupted"); f.current.insert("recovery_required", true);
                Source::json(r, {{"mission", f.current}, {"recovery", QJsonObject{{"task_id", A}, {"revision", 9},
                    {"token", QString(64, 'f')}, {"blocked_reason", QJsonValue::Null}, {"actions", QJsonArray{}}, {"checks", QJsonArray{}},
                    {"checkpoint_id", QJsonValue::Null}, {"requires_confirmation", true}, {"evidence", QJsonValue::Null}}}}, 202);
            } else {
                EXPECT_EQ(r.body.value("expected_revision").toInteger(), 9); EXPECT_EQ(r.body.value("recovery_token").toString(), QString(64, 'f'));
                f.current = mission(A, 10, "running"); Source::json(r, {{"mission", f.current}, {"recovery", QJsonValue::Null}}, 202);
            }
            return true;
        };
        c.prepareRecovery(); QTRY_COMPARE(c.revision(), 9); QTRY_VERIFY(c.synchronized()); QVERIFY(!c.recovery().isEmpty());
        QCOMPARE(f.posts("/resume"), 1); QVERIFY(!c.approval()->available()); c.confirmRecovery();
        QTRY_COMPARE(c.status(), "running"); QCOMPARE(c.revision(), 10); QCOMPARE(f.posts("/resume"), 2); QVERIFY(c.recovery().isEmpty());
    }
    void createSelectionAndClearPendingCreate()
    {
        Fixture f; Request held; bool hold = false;
        f.intercept = [&](const Request &r) { if (r.method != "POST" || !r.path.endsWith("/missions")) return false;
            if (hold) held = r; else Source::json(r, f.current, 202); return true; };
        MissionController c; c.setBaseUrl(f.source.url());
        c.createMission({{"repository_path", "C:/fixture"}, {"request", "修复错误"}});
        QTRY_VERIFY(c.synchronized()); QCOMPARE(c.taskId(), A); QCOMPARE(c.missions()->count(), 1);
        hold = true; c.createMission({{"repository_path", "C:/fixture"}, {"request", "另一任务"}}); QTRY_VERIFY(held.socket);
        c.clearSelection(); Source::json(held, mission(B), 202); QTest::qWait(100); QVERIFY(c.taskId().isEmpty()); QVERIFY(!c.busy());
    }
    void recoveryPreviewSurvivesItsOwnLateSseEvent()
    {
        Fixture f; f.current = mission(A, 8, "interrupted");
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.synchronized()); QTRY_COMPARE(f.streams.size(), 1);
        Request heldGraph; bool prepared = false;
        QSignalSpy events(&c, &MissionController::eventReceived);
        f.intercept = [&](const Request &r) {
            if (prepared && r.path.endsWith("/graph")) { heldGraph = r; return true; }
            if (!r.path.endsWith("/resume")) return false;
            if (!r.body.contains("recovery_token")) {
                prepared = true; f.current = mission(A, 9, "interrupted"); f.current.insert("recovery_required", true);
                Source::json(r, {{"mission", f.current}, {"recovery", QJsonObject{{"task_id", A}, {"revision", 9},
                    {"token", QString(64, 'f')}, {"blocked_reason", QJsonValue::Null}}}}, 202);
            } else {
                EXPECT_EQ(r.body.value("expected_revision").toInteger(), 9);
                prepared = false; f.current = mission(A, 10, "running");
                Source::json(r, {{"mission", f.current}, {"recovery", QJsonValue::Null}}, 202);
            }
            return true;
        };
        c.prepareRecovery(); QTRY_VERIFY(heldGraph.socket); QVERIFY(!c.recovery().isEmpty());
        f.streams.last().socket->write(missionFrame(9)); QTRY_COMPARE(events.count(), 1);
        QCOMPARE(c.recovery().value("token").toString(), QString(64, 'f'));
        Source::json(heldGraph, graph(f.current)); QTRY_VERIFY(c.synchronized());
        c.confirmRecovery(); QTRY_COMPARE(c.status(), "running"); QCOMPARE(f.posts("/resume"), 2);
    }
    void reconnectAtSameRevisionInvalidatesRecoveryPreview_data()
    {
        QTest::addColumn<bool>("pending");
        QTest::newRow("displayed-preview") << false;
        QTest::newRow("in-flight-preview") << true;
    }
    void reconnectAtSameRevisionInvalidatesRecoveryPreview()
    {
        QFETCH(bool, pending);
        Fixture f;
        f.current = mission(A, 8, "interrupted");
        f.current["recovery_required"] = true;
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_COMPARE(f.streams.size(), 1);
        const QJsonObject plan{{"task_id", A}, {"revision", 8}, {"token", QString(64, 'a')},
                               {"blocked_reason", QJsonValue::Null}};
        const QJsonObject reply{{"mission", f.current}, {"recovery", plan}};
        Request held;
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/resume")) return false;
            if (pending) held = r;
            else Source::json(r, reply, 202);
            return true;
        };
        c.prepareRecovery();
        QTRY_COMPARE(f.posts("/resume"), 1);
        if (pending) {
            QVERIFY(held.socket);
            QVERIFY(c.busy());
        } else {
            QTRY_VERIFY(c.synchronized() && !c.recovery().isEmpty());
            c.refresh();
            QTRY_VERIFY(c.synchronized());
            QCOMPARE(c.recovery(), plan.toVariantMap());
        }
        f.streams.last().socket->disconnectFromHost();
        QTRY_COMPARE_WITH_TIMEOUT(f.streams.size(), 2, 5000);
        if (pending) Source::json(held, reply, 202);
        QTRY_VERIFY(c.synchronized() && !c.busy());
        QCOMPARE(c.revision(), 8);
        QVERIFY(c.recovery().isEmpty());
        c.confirmRecovery();
        QVERIFY(!c.busy());
        QCOMPARE(f.posts("/resume"), 1);
    }
    void feedbackChecksBothVersionsAndNeverReplaysAfterConflict()
    {
        Fixture f; f.current = mission(A, 8, "succeeded");
        const QString path = "src/main.cpp", hash(64, 'a'), version(64, 'e');
        auto index = taskChanges(A);
        index["can_revise"] = true;
        index["files"] = QJsonArray{QJsonObject{{"path", path}, {"version_id", version}, {"kept", false},
            {"change_type", "added"}, {"before_sha256", QJsonValue::Null}, {"after_sha256", hash}}};
        Request held;
        f.intercept = [&](const Request &r) {
            if (r.path.contains("/changes?")) Source::json(r, index);
            else if (r.path.contains("/changes/file?")) Source::json(r, {
                {"path", path}, {"comparison_id", index.value("comparison_id")}, {"change_type", "added"},
                {"availability", "full"}, {"unified_diff", QJsonValue::Null},
                {"before", QJsonObject{{"exists", false}, {"sha256", QJsonValue::Null}, {"text", QJsonValue::Null}}},
                {"after", QJsonObject{{"exists", true}, {"sha256", hash}, {"text", "run();"}}}});
            else if (r.path.endsWith("/changes/revise")) held = r;
            else return false;
            return true;
        };
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        auto *review = c.changeReview();
        QSignalSpy accepted(review, &ChangeReview::revisionAccepted);
        review->open("", 0);
        QTRY_VERIFY(review->canRevise());
        const auto candidate = review->candidateId();
        auto submit = [&](const QString &id, const QString &fileVersion) {
            review->revise(id, fileVersion, path, 1, 0, 1, 3, "空输入时直接返回");
        };
        submit(QString(64, 'd'), version);
        submit(candidate, QString(64, 'b'));
        QVERIFY(!c.busy() && !review->decisionError().isEmpty());
        submit(candidate, version);
        submit(candidate, version);
        QVERIFY(review->revising() && c.busy() && !review->canRevise());
        QTRY_VERIFY(held.socket);
        index["candidate_id"] = QString(64, 'd');
        Source::json(held, conflict("comparison_changed"), 409);
        QTRY_VERIFY(review->canRevise() && review->candidateId() != candidate);
        QCOMPARE(review->fileVersion(), version);
        QCOMPARE(accepted.count(), 0);
        QVERIFY(!review->decisionError().isEmpty() && !review->revising());
        QCOMPARE(f.posts("/changes/revise"), 1);
    }
    void candidateScopeAndWriterResumeOnFinishedGraph()
    {
        Fixture f; f.current = mission(A, 42, "succeeded");
        auto proposal = protocolExample("mission_scope_expansion_preview");
        proposal["node_id"] = "candidate_1_implementer";
        auto index = taskChanges(A);
        index["candidate_status"] = "awaiting_scope";
        index["pending_scope_node"] = proposal.value("node_id");
        Request held;
        f.intercept = [&](const Request &r) {
            if (r.path.contains("/changes?")) Source::json(r, index);
            else if (r.path.endsWith("/scope-expansion")) Source::json(r, proposal);
            else if (r.path.endsWith("/approvals")) held = r;
            else return false;
            return true;
        };
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        auto *approval = c.approval();
        QTRY_VERIFY(approval->scopeAvailable());
        QVERIFY(!approval->available() && !c.delivery()->candidateValidated());
        QVERIFY(!c.delivery()->abandonBlockReason().isEmpty());
        approval->decideScopeExpansion(approval->scopeExpansion(), true);
        QTRY_VERIFY(held.socket);
        QCOMPARE(held.body.value("approval_type").toString(), "scope_expansion");
        QCOMPARE(held.body.value("scope_hash"), proposal.value("scope_hash"));
        f.current = mission(A, 43, "succeeded");
        proposal["revision"] = 43; proposal["status"] = "approved";
        index["candidate_status"] = "editing";
        index["pending_scope_node"] = QJsonValue::Null;
        Source::json(held, f.current, 202);
        QTRY_VERIFY(c.connectionState() == "connected" && !approval->scopeAvailable());
        QSignalSpy events(&c, &MissionController::eventReceived);
        f.current = mission(A, 44, "succeeded");
        index["candidate_id"] = QString(64, 'd');
        const auto cursor = A + ":44";
        const QJsonObject event{{"event_id", cursor}, {"task_id", A}, {"task_revision", 44},
            {"timestamp", "2026-10-27T08:00:01Z"}, {"event_type", "workspace.file_changed"},
            {"node_id", proposal.value("node_id")}, {"actor", "agent"},
            {"data", QJsonObject{{"path", "src/main.cpp"}, {"attempt", 1}, {"after_sha256", QString(64, 'a')}}}};
        f.streams.last().socket->write("id: " + cursor.toUtf8() + "\nevent: workspace.file_changed\ndata: "
            + QJsonDocument(event).toJson(QJsonDocument::Compact) + "\n\n");
        QTRY_COMPARE(events.count(), 1);
        QTRY_COMPARE(c.changeReview()->candidateId(), QString(64, 'd'));
        index["candidate_status"] = "ready";
        index["bundle_id"] = B;
        QTRY_VERIFY(c.delivery()->candidateValidated() && c.connectionState() == "disconnected");
        QCOMPARE(c.changeReview()->bundleId(), B);
    }
    void deliveryWaitsForTheCurrentCandidateOnReopen()
    {
        Fixture f; f.current = mission(A, 8, "succeeded");
        Request held;
        f.intercept = [&](const Request &r) {
            if (!r.path.contains("/changes?")) return false;
            held = r;
            return true;
        };
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A);
        QTRY_VERIFY(c.synchronized() && held.socket);
        QVERIFY(!c.delivery()->candidateValidated());
        Source::json(held, conflict("workspace_changed"), 409);
        QTRY_COMPARE(c.changeReview()->candidateStatus(), "unavailable");
        QVERIFY(!c.delivery()->candidateValidated());
        c.delivery()->prepare();
        QCOMPARE(f.posts("/delivery"), 0);
        auto index = taskChanges(A);
        index["candidate_status"] = "ready";
        index["bundle_id"] = B;
        f.intercept = [&](const Request &r) {
            if (r.path.contains("/changes?")) Source::json(r, index);
            else if (r.path.endsWith("/delivery"))
                Source::json(r, {{"mission", f.current}, {"delivery", QJsonObject{{"task_id", A}, {"token", QString(64, 'f')}}}});
            else return false;
            return true;
        };
        c.refresh();
        QTRY_VERIFY(c.synchronized() && c.delivery()->candidateValidated());
        c.delivery()->prepare();
        QTRY_VERIFY(c.delivery()->canConfirm());
        index["candidate_id"] = QString(64, 'd');
        index["bundle_id"] = A;
        c.refresh();
        QTRY_COMPARE(c.changeReview()->bundleId(), A);
        QTRY_VERIFY(c.synchronized());
        QVERIFY(c.delivery()->preview().isEmpty());
        QVERIFY(!c.delivery()->canConfirm());
        QCOMPARE(c.revision(), 8);
    }
    void deliveryPreviewOnlyExpiresOnNewerRevision()
    {
        Fixture f; f.current = mission(A, 8, "succeeded");
        MissionController c; c.setBaseUrl(f.source.url()); c.selectMission(A); QTRY_VERIFY(c.synchronized() && c.delivery()->candidateValidated());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/delivery")) return false;
            Source::json(r, {{"mission", f.current}, {"delivery", QJsonObject{{"task_id", A}, {"token", QString(64, 'f')}}}}); return true;
        };
        c.delivery()->prepare(); QTRY_VERIFY(c.delivery()->canConfirm());
        c.delivery()->invalidatePreviewBefore(8); QVERIFY(c.delivery()->canConfirm());
        c.delivery()->invalidatePreviewBefore(9); QVERIFY(!c.delivery()->canConfirm());
        c.delivery()->prepare(); QTRY_VERIFY(c.delivery()->canConfirm());
        c.delivery()->setCandidate("validating", QString(64, 'd'));
        QVERIFY(!c.delivery()->canConfirm());
        c.delivery()->prepare();
        QCOMPARE(f.posts("/delivery"), 2);
        c.delivery()->setCandidate("ready", QString(64, 'd'));
        QVERIFY(!c.delivery()->canConfirm());
        auto original = f.current;
        original["status"] = "retryable";
        original["recovery_required"] = true;
        c.delivery()->setMission(original);
        QVERIFY(c.delivery()->canPreview());
        QVERIFY(c.delivery()->candidateValidated());
        QVERIFY(c.delivery()->abandonBlockReason().isEmpty());
    }
    void missionSignalCanDeleteControllerDuringSnapshotCommit()
    {
        Fixture f; QPointer<MissionController> c = new MissionController;
        c->setBaseUrl(f.source.url());
        connect(c, &MissionController::missionChanged, this, [c] {
            if (c && c->revision() == 8) delete c.data();
        });
        c->selectMission(A); QTRY_VERIFY(c.isNull());
    }
    void modelResetCanSwitchMissionDuringSnapshotCommit()
    {
        Fixture f; MissionController c; c.setBaseUrl(f.source.url()); bool switched = false;
        connect(c.graph(), &QAbstractItemModel::modelReset, this, [&] {
            if (switched || c.graph()->taskId() != A) return;
            switched = true; f.current = mission(B, 11); c.selectMission(B);
        });
        c.selectMission(A); QTRY_VERIFY(switched); QTRY_VERIFY(c.synchronized());
        QCOMPARE(c.taskId(), B); QCOMPARE(c.graph()->taskId(), B); QCOMPARE(c.revision(), 11);
        QCOMPARE(c.approval()->review().value("task_id").toString(), B);
        QVERIFY(c.approval()->available());
    }
    void approvalResponseCanDeleteOwningMissionController()
    {
        Fixture f; QPointer<MissionController> c = new MissionController;
        c->setBaseUrl(f.source.url()); c->selectMission(A); QTRY_VERIFY(c->approval()->available());
        connect(c->approval(), &ApprovalController::snapshotReceived, this, [c] { delete c.data(); });
        c->approval()->approve(); QTRY_VERIFY(c.isNull()); QCOMPARE(f.posts("/approvals"), 1);
    }
    void approvalConflictSignalCanDeleteOwningMissionController()
    {
        Fixture f; QPointer<MissionController> c = new MissionController;
        c->setBaseUrl(f.source.url()); c->selectMission(A); QTRY_VERIFY(c->approval()->available());
        f.intercept = [](const Request &r) {
            if (!r.path.endsWith("/approvals")) return false;
            Source::json(r, conflict(), 409); return true;
        };
        connect(c->approval(), &ApprovalController::refreshRequired, this, [c] { delete c.data(); });
        c->approval()->approve(); QTRY_VERIFY(c.isNull()); QCOMPARE(f.posts("/approvals"), 1);
    }
    void deliveryResponseCanDeleteOwningMissionController()
    {
        Fixture f; f.current = mission(A, 8, "succeeded");
        QPointer<MissionController> c = new MissionController;
        c->setBaseUrl(f.source.url()); c->selectMission(A); QTRY_VERIFY(c->synchronized() && c->delivery()->candidateValidated());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/delivery")) return false;
            Source::json(r, {{"mission", f.current}, {"delivery", QJsonObject{{"task_id", A}, {"token", QString(64, 'f')}}}});
            return true;
        };
        connect(c->delivery(), &DeliveryController::snapshotReceived, this, [c] { delete c.data(); });
        c->delivery()->prepare("patch"); QTRY_VERIFY(c.isNull()); QCOMPARE(f.posts("/delivery"), 1);
    }
    void deliveryResponseDoesNotExposeOldRevisionDuringChangedSignal()
    {
        Fixture f; f.current = mission(A, 8, "succeeded"); MissionController c;
        c.setBaseUrl(f.source.url()); c.selectMission(A); QTRY_VERIFY(c.synchronized() && c.delivery()->candidateValidated());
        f.intercept = [&](const Request &r) {
            if (!r.path.endsWith("/delivery")) return false;
            if (r.body.contains("token")) f.current = mission(A, 9, "succeeded");
            Source::json(r, {{"mission", f.current}, {"delivery", QJsonObject{{"task_id", A}, {"token", QString(64, 'f')}}}});
            return true;
        };
        c.delivery()->prepare("patch"); QTRY_VERIFY(c.delivery()->canConfirm());
        bool oldRevisionEnabled = false;
        connect(c.delivery(), &DeliveryController::changed, this, [&] {
            if (f.current.value("current_revision").toInteger() == 9 && c.revision() == 8
                && c.delivery()->canPreview()) oldRevisionEnabled = true;
        });
        c.delivery()->confirm(); QTRY_COMPARE(c.revision(), 9); QTRY_VERIFY(c.synchronized());
        QVERIFY(!oldRevisionEnabled); QCOMPARE(f.posts("/delivery"), 2);
    }
};
QTEST_GUILESS_MAIN(MissionControllerTests)
#include "tst_mission_controller.moc"
