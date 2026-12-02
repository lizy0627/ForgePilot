#pragma once
#include <QJsonObject>
#include <QNetworkAccessManager>
#include <QNetworkReply>
#include <QVariantMap>

class BuildRepairClient : public QObject {
    Q_OBJECT
    Q_PROPERTY(QVariantMap record READ record NOTIFY changed)
    Q_PROPERTY(bool busy READ busy NOTIFY changed)
    Q_PROPERTY(QString error READ error NOTIFY changed)
public:
    using QObject::QObject;
    ~BuildRepairClient() override;
    QVariantMap record() const { return m_record.toVariantMap(); }
    bool busy() const { return m_reply != nullptr; }
    QString error() const { return m_error; }
    void setContext(const QUrl &baseUrl, const QString &task);
    Q_INVOKABLE void refresh();
    Q_INVOKABLE void act(const QString &action, const QVariantMap &reviewed);
signals:
    void changed();
    void continued(const QString &task);
private:
    void request(const QString &action, const QJsonObject &body);
    QNetworkAccessManager m_network;
    QNetworkReply *m_reply = nullptr;
    QUrl m_backend;
    QString m_task, m_error;
    QJsonObject m_record;
};
