#include "ApiRequestGroup.h"
#include "Protocol.h"
#include <QNetworkProxy>
#include <QNetworkReply>

ApiRequestGroup::ApiRequestGroup(QObject *parent) : QObject(parent)
{
    m_network.setProxy(QNetworkProxy::NoProxy);
}
bool ApiRequestGroup::setBaseUrl(const QUrl &url, PendingRequests pending)
{
    if (!Protocol::validBaseUrl(url)) return false;
    if (pending == PendingRequests::Abort) abortPending();
    m_base = url;
    return true;
}
void ApiRequestGroup::abortPending()
{
    const auto pending = m_pending;
    m_pending.clear();
    m_requests.clear();
    m_rejections.clear();
    for (auto *reply : pending) { reply->disconnect(this); reply->abort(); reply->deleteLater(); }
}
void ApiRequestGroup::abortRequest(quint64 serial)
{
    m_rejections.remove(serial);
    auto *reply = m_requests.take(serial);
    if (!reply) return;
    m_pending.remove(reply);
    reply->disconnect(this);
    reply->abort();
    reply->deleteLater();
}
