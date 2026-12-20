#include "MissionApi.h"
#include "JsonHttp.h"
#include "MissionProtocol.h"
#include "Protocol.h"
#include <QTimer>

namespace {
QJsonObject changeScope(const QString &nodeId, int attempt)
{
    if (nodeId.isEmpty()) return {{"scope", "task"}};
    return {{"scope", "node"}, {"node_id", nodeId}, {"attempt", attempt}};
}
}

quint64 MissionApi::previewMission(const MissionDraft &draft)
{
    return previewRequest(draft.previewRequest());
}

quint64 MissionApi::discardMissionPreview(const QString &token, const QUrl &backend)
{
    return sendMission("mission.discard_preview", {}, {{"preview_token", token}}, backend);
}

quint64 MissionApi::createMission(const MissionDraft &draft, const QString &previewToken, const QJsonArray &selectedSkills)
{
    auto body = draft.createRequest(previewToken);
    if (!selectedSkills.isEmpty()) body.insert("selected_skills", selectedSkills);
    return createRequest(body);
}

quint64 MissionApi::approveMission(const QString &taskId, const MissionDecision &decision)
{
    return approvalRequest(taskId, decision.toRequest());
}

quint64 MissionApi::previewRequest(const QJsonObject &body, const QUrl &backend)
{
    return sendMission("mission.preview", {}, body, backend);
}

quint64 MissionApi::createRequest(QJsonObject body)
{
    if (body.value("selected_skills") == QJsonValue(QJsonArray{})) body.remove("selected_skills");
    return sendMission("mission.create", {}, body);
}

quint64 MissionApi::approvalRequest(const QString &taskId, const QJsonObject &body)
{
    return sendMission("mission.approve", taskId, body);
}

quint64 MissionApi::listMissions(const QString &before, const QString &repositoryPath, const QString &status) {
    return sendMission("mission.list", {}, {{"before", before}, {"repository_path", repositoryPath}, {"status", status}});
}
quint64 MissionApi::getMission(const QString &id) { return sendMission("mission.get", id); }
quint64 MissionApi::getMissionGraph(const QString &id) { return sendMission("mission.graph", id); }
quint64 MissionApi::getMissionSkills(const QString &id) { return sendMission("mission.skills", id); }
quint64 MissionApi::getMissionScopeExpansion(const QString &id) { return sendMission("mission.scope-expansion", id); }
quint64 MissionApi::getMissionArtifacts(const QString &id) { return sendMission("mission.artifacts", id); }
quint64 MissionApi::getMissionArtifact(const QString &id, const QString &artifactId) { return sendMission("mission.artifact", id, {{"artifact_id", artifactId}}); }
quint64 MissionApi::getMissionDiff(const QString &id) { return sendMission("mission.diff", id); }
quint64 MissionApi::getChangeFiles(const QString &id, const QString &node, int attempt)
{
    return sendMission("mission.changes", id, changeScope(node, attempt));
}
quint64 MissionApi::getChangeFile(const QString &id, const QString &node, int attempt,
                                  const QString &path, const QString &comparisonId)
{
    auto query = changeScope(node, attempt);
    query.insert("path", path);
    query.insert("comparison_id", comparisonId);
    return sendMission("mission.changes/file", id, query);
}
quint64 MissionApi::decideChanges(const QString &id, const QJsonObject &decision)
{
    return sendMission("mission.changes/decision", id, decision);
}
quint64 MissionApi::reviseChanges(const QString &id, const QJsonObject &feedback)
{
    return sendMission("mission.changes/revise", id, feedback);
}
quint64 MissionApi::revalidateChanges(const QString &id, const QString &candidateId)
{
    return sendMission("mission.changes/revalidate", id, {{"candidate_id", candidateId}});
}
quint64 MissionApi::getMissionValidation(const QString &id) { return sendMission("mission.validation", id); }
quint64 MissionApi::deleteMission(const QString &id, qint64 revision) { return sendMission("mission.delete", id, {{"expected_revision", revision}}); }
quint64 MissionApi::cancelMission(const QString &id, qint64 revision) { return sendMission("mission.cancel", id, {{"expected_revision", revision}}); }
quint64 MissionApi::retryMission(const QString &id, qint64 revision, const QString &nodeId) {
    QJsonObject body{{"expected_revision", revision}};
    if (!nodeId.isEmpty()) body.insert("node_id", nodeId);
    return sendMission("mission.retry", id, body);
}
quint64 MissionApi::resumeMission(const QString &id, qint64 revision, const QString &token) {
    QJsonObject body{{"expected_revision", revision}};
    if (!token.isEmpty()) body.insert("recovery_token", token);
    return sendMission("mission.resume", id, body);
}
quint64 MissionApi::deliverMission(const QString &taskId, qint64 revision, const QString &mode,
                                   const QString &targetBranch, const QString &token)
{
    QJsonObject body{{"expected_revision", revision}, {"mode", mode}};
    if (!targetBranch.isEmpty()) body.insert("target_branch", targetBranch);
    if (!token.isEmpty()) body.insert("token", token);
    return sendMission("mission.delivery", taskId, body);
}

quint64 MissionApi::recommendSkills(const QJsonObject &body, const QUrl &backend)
{ return sendMission("mission.recommendations", {}, body, backend); }
quint64 MissionApi::rejectRequest(const QString &op, const QString &id, const QString &code) {
    const auto serial = ++m_next;
    m_rejections.insert(serial);
    QTimer::singleShot(0, this, [this, serial, op, id, code] {
        if (m_rejections.remove(serial)) emit requestError(serial, op, id, 0, code, MissionProtocol::errorMessage(code));
    });
    return serial;
}
quint64 MissionApi::sendMission(const QString &op, const QString &id, const QJsonObject &body, const QUrl &backend) {
    if (!backend.isEmpty() && !Protocol::validBaseUrl(backend)) return rejectRequest(op, id, "invalid_request");
    const bool needsTaskId = !QSet<QString>{"mission.create", "mission.recommendations", "mission.preview",
        "mission.discard_preview", "mission.list"}.contains(op);
    if (needsTaskId && !MissionProtocol::validId(id)) return rejectRequest(op, id, "invalid_task_id");
    if (!MissionProtocol::validRequest(op, body)) return rejectRequest(op, id, "invalid_request");
    const auto serial = ++m_next;
    QString path = id.isEmpty() ? QString{} : '/' + id;
    const auto action = op.mid(8);
    const bool readOnly = QSet<QString>{"get", "list", "graph", "skills", "scope-expansion", "artifacts", "artifact", "diff", "validation", "changes", "changes/file"}.contains(action);
    if (action == "discard_preview") path += "/previews/" + body.value("preview_token").toString();
    else if (action == "approve") path += "/approvals";
    else if (action == "artifact") path += "/artifacts/" + body.value("artifact_id").toString();
    else if (action != "create" && action != "get" && action != "list" && action != "delete") path += '/' + action;
    const auto &base = backend.isEmpty() ? m_base : backend;
    auto url = action == "recommendations" ? base.resolved(QUrl("/api/v2/skills/recommendations"))
                                           : MissionProtocol::endpoint(base, path);
    if (action == "list" || action == "changes" || action == "changes/file" || action == "delete") {
        QStringList query;
        if (action == "list") query.append("limit=20");
        for (auto it = body.begin(); it != body.end(); ++it) {
            const auto value = it.value().toVariant().toString();
            if (!value.isEmpty())
                query.append(it.key() + '=' + QString::fromLatin1(QUrl::toPercentEncoding(value)));
        }
        url.setQuery(query.join('&'), QUrl::StrictMode);
    }
    const QByteArray method = action == "discard_preview" || action == "delete" ? "DELETE" : readOnly ? "GET" : "POST";
    auto *reply = JsonHttp::send(m_network, this, method, url,
        method == "POST" ? body : QJsonObject{}, 64 * 1024 * 1024,
        [=, this](QNetworkReply *completed, const JsonHttp::Response &response) {
            if (!m_pending.remove(completed)) return;
            m_requests.remove(serial);
            QString code;
            const auto status = response.status;
            if (response.exceededLimit) code = "response_limit";
            else if (!status) code = "network_error";
            else if (status < 200 || status >= 300) {
                code = !response.invalidJson && MissionProtocol::validError(response.body, id)
                    ? response.body.value("error").toObject().value("code").toString() : "invalid_response";
            } else if (response.networkError != QNetworkReply::NoError) code = "network_error";
            else if (response.invalidJson || !MissionProtocol::validResponse(op, id, response.body)
                || ((action == "recommendations" || action == "skills" || action == "delete") && status != 200)
                || ((action == "create" || action == "approve" || action == "retry" || action == "resume") && status != 202)
                || (action == "changes" && (response.body.value("scope") != body.value("scope")
                    || response.body.value("node_id").toString() != body.value("node_id").toString()
                    || response.body.value("attempt").toInteger() != body.value("attempt").toInteger()))
                || (action == "changes/file" && (response.body.value("path") != body.value("path")
                    || response.body.value("comparison_id") != body.value("comparison_id")))
                || (action == "artifact" && response.body.value("artifact_id") != body.value("artifact_id"))) code = "invalid_response";
            if (!code.isEmpty()) {
                const bool creationDetail = (action == "preview" || action == "create")
                    && MissionProtocol::validError(response.body, id);
                emit requestError(serial, op, id, status, code, creationDetail
                    ? response.body.value("error").toObject().value("message").toString()
                    : MissionProtocol::errorMessage(code, status));
            }
            else emit responseReceived(serial, op, id, response.body);
        }, readOnly, true); // Mutations are never replayed by Qt after a dropped connection.
    m_pending.insert(reply);
    m_requests.insert(serial, reply);
    return serial;
}
