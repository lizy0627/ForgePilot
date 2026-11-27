#include "MissionApi.h"
#include "AgentApiClient.h"

quint64 MissionApi::previewMission(const MissionDraft &draft)
{
    return previewRequest(draft.previewRequest());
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
