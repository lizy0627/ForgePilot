#include "MissionApi.h"
#include "AgentApiClient.h"

quint64 MissionApi::previewMission(const MissionDraft &draft)
{
    return previewRequest(draft.previewRequest());
}

quint64 MissionApi::discardMissionPreview(const QString &token, const QUrl &backend)
{
    return m_transport.sendMission("mission.discard_preview", {}, {{"preview_token", token}}, backend);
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
    return m_transport.sendMission("mission.preview", {}, body, backend);
}

quint64 MissionApi::createRequest(QJsonObject body)
{
    if (body.value("selected_skills") == QJsonValue(QJsonArray{})) body.remove("selected_skills");
    return m_transport.sendMission("mission.create", {}, body);
}

quint64 MissionApi::approvalRequest(const QString &taskId, const QJsonObject &body)
{
    return m_transport.sendMission("mission.approve", taskId, body);
}

quint64 MissionApi::listMissions(const QString &before, const QString &repositoryPath, const QString &status) {
    return m_transport.sendMission("mission.list", {}, {{"before", before}, {"repository_path", repositoryPath}, {"status", status}});
}
quint64 MissionApi::getMission(const QString &id) { return m_transport.sendMission("mission.get", id); }
quint64 MissionApi::getMissionGraph(const QString &id) { return m_transport.sendMission("mission.graph", id); }
quint64 MissionApi::getMissionSkills(const QString &id) { return m_transport.sendMission("mission.skills", id); }
quint64 MissionApi::getMissionScopeExpansion(const QString &id) { return m_transport.sendMission("mission.scope-expansion", id); }
quint64 MissionApi::getMissionArtifacts(const QString &id) { return m_transport.sendMission("mission.artifacts", id); }
quint64 MissionApi::getMissionArtifact(const QString &id, const QString &artifactId) { return m_transport.sendMission("mission.artifact", id, {{"artifact_id", artifactId}}); }
quint64 MissionApi::getMissionDiff(const QString &id) { return m_transport.sendMission("mission.diff", id); }
quint64 MissionApi::getMissionValidation(const QString &id) { return m_transport.sendMission("mission.validation", id); }
quint64 MissionApi::cancelMission(const QString &id, qint64 revision) { return m_transport.sendMission("mission.cancel", id, {{"expected_revision", revision}}); }
quint64 MissionApi::retryMission(const QString &id, qint64 revision, const QString &nodeId) {
    QJsonObject body{{"expected_revision", revision}};
    if (!nodeId.isEmpty()) body.insert("node_id", nodeId);
    return m_transport.sendMission("mission.retry", id, body);
}
quint64 MissionApi::resumeMission(const QString &id, qint64 revision, const QString &token) {
    QJsonObject body{{"expected_revision", revision}};
    if (!token.isEmpty()) body.insert("recovery_token", token);
    return m_transport.sendMission("mission.resume", id, body);
}
quint64 MissionApi::deliverMission(const QString &taskId, qint64 revision, const QString &mode,
                                   const QString &targetBranch, const QString &token)
{
    QJsonObject body{{"expected_revision", revision}, {"mode", mode}};
    if (!targetBranch.isEmpty()) body.insert("target_branch", targetBranch);
    if (!token.isEmpty()) body.insert("token", token);
    return deliveryRequest(taskId, body);
}

quint64 MissionApi::deliveryRequest(const QString &taskId, const QJsonObject &body)
{
    return m_transport.sendMission("mission.delivery", taskId, body);
}
