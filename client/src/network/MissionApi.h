#pragma once
#include "MissionRequest.h"
#include "ApiRequestGroup.h"
#include <QJsonArray>
#include <QUrl>

class MissionApi : public ApiRequestGroup {
public:
    using ApiRequestGroup::ApiRequestGroup;
    quint64 recommendSkills(const QJsonObject &body, const QUrl &backend = {});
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
    quint64 getChangeFiles(const QString &taskId, const QString &nodeId, int attempt);
    quint64 decideChanges(const QString &taskId, const QJsonObject &decision);
    quint64 reviseChanges(const QString &taskId, const QJsonObject &feedback);
    quint64 revalidateChanges(const QString &taskId, const QString &candidateId);
    quint64 getChangeFile(const QString &taskId, const QString &nodeId, int attempt,
                          const QString &path, const QString &comparisonId);
    quint64 getMissionValidation(const QString &taskId);
    quint64 deleteMission(const QString &taskId, qint64 revision);
    quint64 cancelMission(const QString &taskId, qint64 revision);
    quint64 retryMission(const QString &taskId, qint64 revision, const QString &nodeId = {});
    quint64 resumeMission(const QString &taskId, qint64 revision, const QString &token = {});
    quint64 deliverMission(const QString &taskId, qint64 revision, const QString &mode,
                           const QString &targetBranch = {}, const QString &token = {});
    quint64 previewRequest(const QJsonObject &body, const QUrl &backend = {});
    quint64 createRequest(QJsonObject body);
    quint64 approvalRequest(const QString &taskId, const QJsonObject &body);
private:
    quint64 sendMission(const QString &operation, const QString &taskId = {}, const QJsonObject &body = {},
                        const QUrl &backend = {});
    quint64 rejectRequest(const QString &operation, const QString &taskId, const QString &code);
};
