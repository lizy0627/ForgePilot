#pragma once
#include <QJsonObject>
#include <QNetworkAccessManager>
#include <QSet>
#include <QHash>

class ApiRequestGroup : public QObject {
    Q_OBJECT
public:
    explicit ApiRequestGroup(QObject *parent = nullptr);
    ~ApiRequestGroup() override { abortPending(); }
    QUrl baseUrl() const { return m_base; }
    enum class PendingRequests { Abort, Keep };
    bool setBaseUrl(const QUrl &url, PendingRequests pending = PendingRequests::Abort);
    void abortRequest(quint64 requestId); // Silent local detach, never a server-side cancel.
    void abortPending(); // Detach requests; never issues a task cancellation.
signals:
    void responseReceived(quint64 requestId, const QString &operation, const QString &taskId, const QJsonObject &body);
    void requestError(quint64 requestId, const QString &operation, const QString &taskId,
                      int status, const QString &code, const QString &message);
protected:
    QNetworkAccessManager m_network;
    QUrl m_base{"http://127.0.0.1:8765"};
    QSet<QNetworkReply *> m_pending;
    QHash<quint64, QNetworkReply *> m_requests;
    QSet<quint64> m_rejections;
    quint64 m_next = 0;
};
