#pragma once
#include "JsonHttp.h"

class RagApi {
public:
    using Callback = std::function<void(QNetworkReply *, const JsonHttp::Response &)>;
    RagApi();
    QUrl baseUrl() const { return m_base; }
    void setBaseUrl(const QUrl &base) { m_base = base; }
    QNetworkReply *status(const QString &repository, Callback done);
    QNetworkReply *buildIndex(const QString &repository, Callback done);
    QNetworkReply *cancelIndex(const QString &repository, Callback done);
    QNetworkReply *deleteIndex(const QString &repository, Callback done);
    QNetworkReply *openEvents(const QString &repository, const QString &operationId, qint64 revision);
private:
    QUrl url(const QString &path, const QString &repository = {}) const;
    QNetworkReply *send(const QByteArray &method, const QUrl &url, const QJsonObject &body, Callback done);
    QUrl m_base{"http://127.0.0.1:8765"};
    QNetworkAccessManager m_network;
};
