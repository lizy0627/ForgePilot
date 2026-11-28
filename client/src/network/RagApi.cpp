#include "RagApi.h"
#include <QNetworkProxy>

RagApi::RagApi()
{
    m_network.setProxy(QNetworkProxy::NoProxy);
}

QUrl RagApi::url(const QString &path, const QString &repository) const
{
    QUrl url(m_base);
    url.setPath("/api/v1/rag/" + path);
    if (!repository.isEmpty()) {
        // An unescaped '+' in a repository query is decoded as a space.
        url.setQuery("repository_path=" + QString::fromLatin1(QUrl::toPercentEncoding(repository)),
                     QUrl::StrictMode);
    }
    return url;
}

QNetworkReply *RagApi::send(const QByteArray &method, const QUrl &url, const QJsonObject &body, Callback done)
{
    return JsonHttp::send(m_network, &m_network, method, url, body, 1024 * 1024, std::move(done));
}

QNetworkReply *RagApi::status(const QString &repository, Callback done)
{
    return send("GET", url("status", repository), {}, std::move(done));
}

QNetworkReply *RagApi::buildIndex(const QString &repository, Callback done)
{
    return send("POST", url("index"), {{"repository_path", repository}}, std::move(done));
}

QNetworkReply *RagApi::cancelIndex(const QString &repository, Callback done)
{
    return send("POST", url("index/cancel"), {{"repository_path", repository}}, std::move(done));
}

QNetworkReply *RagApi::deleteIndex(const QString &repository, Callback done)
{
    return send("DELETE", url("index", repository), {}, std::move(done));
}

QNetworkReply *RagApi::openEvents(const QString &repository, const QString &operationId, qint64 revision)
{
    QNetworkRequest request(url("index/events", repository));
    request.setRawHeader("Accept", "text/event-stream");
    JsonHttp::authenticate(request);
    if (!operationId.isEmpty() && revision > 0)
        request.setRawHeader("Last-Event-ID", (operationId + ':' + QString::number(revision)).toUtf8());
    request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::ManualRedirectPolicy);
    auto *reply = m_network.get(request);
    reply->setReadBufferSize(128 * 1024);
    return reply;
}
