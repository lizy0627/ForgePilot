#pragma once
#include "MissionRequest.h"
#include <QJsonArray>
#include <QUrl>

class AgentApiClient;

// Shares the owning transport's request IDs, cancellation group and completion signals.
class MissionApi {
public:
    explicit MissionApi(AgentApiClient &transport) : m_transport(transport) {}
    quint64 previewMission(const MissionDraft &draft);
    quint64 discardMissionPreview(const QString &token, const QUrl &backend = {});
    quint64 createMission(const MissionDraft &draft, const QString &previewToken, const QJsonArray &selectedSkills);
    quint64 approveMission(const QString &taskId, const MissionDecision &decision);
    quint64 listMissions(const QString &before = {}, const QString &repositoryPath = {}, const QString &status = {});
    quint64 getMission(const QString &taskId);
    quint64 getMissionGraph(const QString &taskId);
    quint64 getMissionSkills(const QString &taskId);
    quint64 getMissionScopeExpansion(const QString &taskId);
    quint64 getMissionArtifacts(const QString &taskId);
    quint64 getMissionArtifact(const QString &taskId, const QString &artifactId);
    quint64 getMissionDiff(const QString &taskId);
    quint64 getMissionValidation(const QString &taskId);
    quint64 cancelMission(const QString &taskId, qint64 revision);
    quint64 retryMission(const QString &taskId, qint64 revision, const QString &nodeId = {});
    quint64 resumeMission(const QString &taskId, qint64 revision, const QString &token = {});
    quint64 deliverMission(const QString &taskId, qint64 revision, const QString &mode,
                           const QString &targetBranch = {}, const QString &token = {});
private:
    friend class AgentApiClient;
    quint64 previewRequest(const QJsonObject &body, const QUrl &backend = {});
    quint64 createRequest(QJsonObject body);
    quint64 approvalRequest(const QString &taskId, const QJsonObject &body);
    quint64 deliveryRequest(const QString &taskId, const QJsonObject &body);
    AgentApiClient &m_transport;
};
