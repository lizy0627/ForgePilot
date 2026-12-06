#pragma once

#include "models/ChangeLines.h"
#include "network/MissionApi.h"

// Reads the task index for the workbench badge and one selected comparison for the reader.
class ChangeReview : public QObject {
    Q_OBJECT
    Q_PROPERTY(int taskChangeCount READ taskChangeCount NOTIFY changed)
    Q_PROPERTY(bool active READ active NOTIFY changed)
    Q_PROPERTY(QString nodeId READ nodeId NOTIFY changed)
    Q_PROPERTY(int attempt READ attempt NOTIFY changed)
    Q_PROPERTY(QVariantList files READ files NOTIFY changed)
    Q_PROPERTY(QString path READ path NOTIFY changed)
    Q_PROPERTY(QString changeType READ changeType NOTIFY changed)
    Q_PROPERTY(bool loading READ loading NOTIFY changed)
    Q_PROPERTY(QString availability READ availability NOTIFY changed)
    Q_PROPERTY(QString error READ error NOTIFY changed)
    Q_PROPERTY(QString patch READ patch NOTIFY changed)
    Q_PROPERTY(ChangeLines* rows READ rows CONSTANT)
public:
    explicit ChangeReview(MissionApi *api);
    void setTask(const QString &task);
    void refresh(const QJsonArray &nodes);
    void fileChanged(const QString &node, int attempt, const QString &path, const QJsonValue &afterHash);
    Q_INVOKABLE void open(const QString &nodeId, int attempt);
    Q_INVOKABLE void close();
    Q_INVOKABLE void selectFile(const QString &path);

    int taskChangeCount() const;
    bool active() const { return m_active; }
    QString nodeId() const { return m_node; }
    int attempt() const { return m_attempt; }
    QVariantList files() const { return m_files; }
    QString path() const { return m_file.value("path").toString(); }
    QString changeType() const { return m_file.value("change_type").toString(); }
    bool loading() const;
    QString availability() const { return m_availability; }
    QString error() const { return m_error; }
    QString patch() const { return m_patch; }
    ChangeLines *rows() { return &m_rows; }
signals:
    void changed();
private:
    void resetSelection();
    void clearDetail();
    void applyIndex(const QJsonObject &index);
    void loadFile(const QVariantMap &file);
    void requestIndex(bool nodeScope);
    void received(quint64 id, const QString &task, const QJsonObject &body);
    void failed(quint64 id, const QString &code, const QString &message);
    MissionApi *m_api;
    ChangeLines m_rows;
    QJsonObject m_taskIndex;
    QString m_task, m_node, m_version, m_availability, m_error, m_patch;
    int m_attempt = 0;
    bool m_active = false;
    quint64 m_taskRequest = 0, m_nodeRequest = 0, m_fileRequest = 0;
    QVariantList m_files;
    QVariantMap m_file;
};
