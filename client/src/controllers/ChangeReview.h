#pragma once

#include "models/ChangeLines.h"
#include "network/MissionApi.h"
#include <QTimer>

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
    Q_PROPERTY(bool canKeep READ canKeep NOTIFY changed)
    Q_PROPERTY(bool canUndo READ canUndo NOTIFY changed)
    Q_PROPERTY(bool canRevise READ canRevise NOTIFY changed)
    Q_PROPERTY(bool revising READ revising NOTIFY changed)
    Q_PROPERTY(QString candidateId READ candidateId NOTIFY changed)
    Q_PROPERTY(QString fileVersion READ fileVersion NOTIFY changed)
    Q_PROPERTY(QVariantList feedbackHistory READ feedbackHistory NOTIFY changed)
    Q_PROPERTY(bool undoBusy READ undoBusy NOTIFY changed)
    Q_PROPERTY(bool undoPending READ undoPending NOTIFY changed)
    Q_PROPERTY(bool emptyCandidate READ emptyCandidate NOTIFY changed)
    Q_PROPERTY(QString candidateStatus READ candidateStatus NOTIFY changed)
    Q_PROPERTY(QString bundleId READ bundleId NOTIFY changed)
    Q_PROPERTY(bool selectedKept READ selectedKept NOTIFY changed)
    Q_PROPERTY(QString decisionError READ decisionError NOTIFY changed)
    Q_PROPERTY(ChangeLines* rows READ rows CONSTANT)
public:
    explicit ChangeReview(MissionApi *api);
    void setTask(const QString &task);
    void refresh(const QJsonArray &nodes);
    void fileChanged(const QString &node, int attempt, const QString &path, const QJsonValue &afterHash);
    Q_INVOKABLE void open(const QString &nodeId, int attempt);
    Q_INVOKABLE void close();
    Q_INVOKABLE void selectFile(const QString &path);
    Q_INVOKABLE QString decisionVersion(bool all) const;
    Q_INVOKABLE void decide(const QString &action, bool all, const QString &version);
    Q_INVOKABLE void revise(const QString &candidateId, const QString &version, const QString &path,
                            int startLine, int startColumn, int endLine, int endColumn, const QString &requirement);
    Q_INVOKABLE void revalidate();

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
    bool canKeep() const { return !m_decision && m_taskIndex.value("can_keep").toBool(); }
    bool canUndo() const { return !m_decision && m_taskIndex.value("can_undo").toBool(); }
    bool canRevise() const;
    bool revising() const { return m_revising; }
    QString candidateId() const { return m_taskIndex.value("candidate_id").toString(); }
    QString pendingScopeNode() const { return m_taskIndex.value("pending_scope_node").toString(); }
    QString fileVersion() const { return m_file.value("version_id").toString(); }
    QVariantList feedbackHistory() const { return m_taskIndex.value("feedback_history").toArray().toVariantList(); }
    bool undoBusy() const { return m_taskIndex.value("undo_busy").toBool(); }
    bool undoPending() const { return m_taskIndex.value("undo_pending").toBool(); }
    bool emptyCandidate() const { return m_taskIndex.value("empty_candidate").toBool(); }
    QString candidateStatus() const { return m_taskIndex.value("candidate_status").toString(); }
    QString bundleId() const { return m_taskIndex.value("bundle_id").toString(); }
    bool selectedKept() const { return m_file.value("kept").toBool(); }
    QString decisionError() const { return m_decisionError; }
    bool submitting() const { return m_decision != 0; }
    ChangeLines *rows() { return &m_rows; }
signals:
    void changed();
    void submissionChanged();
    void revisionAccepted();
    void refreshMission();
private:
    void resetSelection();
    void clearDetail();
    void applyIndex(const QJsonObject &index);
    void loadFile(const QVariantMap &file);
    void requestIndex(bool nodeScope);
    void received(quint64 id, const QString &task, const QJsonObject &body);
    void failed(quint64 id, int status, const QString &code, const QString &message);
    MissionApi *m_api;
    ChangeLines m_rows;
    QJsonObject m_taskIndex;
    QTimer m_candidateTimer;
    QString m_decisionError;
    quint64 m_decision = 0;
    bool m_revising = false;
    QString m_task, m_node, m_version, m_availability, m_error, m_patch;
    int m_attempt = 0;
    bool m_active = false;
    quint64 m_taskRequest = 0, m_lastTaskRead = 0, m_nodeRequest = 0, m_fileRequest = 0;
    QVariantList m_files;
    QVariantMap m_file;
};
