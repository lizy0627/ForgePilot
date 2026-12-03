#pragma once
#include "ApiRequestGroup.h"

class TaskApi : public ApiRequestGroup {
public:
    using ApiRequestGroup::ApiRequestGroup;
    quint64 createTask(const QString &repositoryPath, const QString &prompt);
    quint64 approveTask(const QString &taskId, int planVersion);
    quint64 feedbackTask(const QString &taskId, int planVersion, const QString &feedback);
    quint64 cancelTask(const QString &taskId, bool reject = false, int planVersion = 0);
    quint64 getTask(const QString &taskId);
    quint64 listTasks(const QString &before = {}, const QString &conversationId = {});
    quint64 getTrace(const QString &taskId, qint64 after = 0);
    quint64 getTraceDetail(const QString &taskId, qint64 sequence);
private:
    quint64 send(const QString &operation, const QString &taskId = {}, const QJsonObject &body = {});
};
