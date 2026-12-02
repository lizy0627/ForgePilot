#pragma once

#include <QJsonObject>
#include <QVariantMap>

struct MissionDraft {
    QString repositoryPath;
    QString baseRef = QStringLiteral("HEAD");
    QStringList baselinePaths;
    QString cmakeSourceDir;
    QString configurePreset, buildPreset, testPreset;
    QString request;
    QString taskType = QStringLiteral("auto");
    bool baselineConfirmed = false;
    bool initializationConfirmed = false;
    QStringList mcpServerIds;
    bool useRag = false;

    static MissionDraft fromForm(const QVariantMap &form);
    QJsonObject previewRequest() const;
    QJsonObject createRequest(const QString &previewToken) const;
};

struct MissionDecision {
    QString approvalType;
    qint64 revision;
    QString taskSpecHash, planHash, scopeHash;
    bool approved;

    QJsonObject toRequest() const;
};
