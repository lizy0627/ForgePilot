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
    quint64 createMission(const MissionDraft &draft, const QString &previewToken, const QJsonArray &selectedSkills);
    quint64 approveMission(const QString &taskId, const MissionDecision &decision);
private:
    friend class AgentApiClient;
    quint64 previewRequest(const QJsonObject &body, const QUrl &backend = {});
    quint64 createRequest(QJsonObject body);
    quint64 approvalRequest(const QString &taskId, const QJsonObject &body);
    AgentApiClient &m_transport;
};
