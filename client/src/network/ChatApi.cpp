#include "ChatApi.h"
#include "JsonHttp.h"
#include <QNetworkProxy>
#include <utility>

namespace {
const QString conversations = QStringLiteral("/api/v1/conversations");
const QString memories = QStringLiteral("/api/v1/memories");
QString conversationPath(const QString &id) { return conversations + '/' + id; }
QString requestPath(const QString &id, const QString &rid) { return conversationPath(id) + "/requests/" + rid; }
QString summaryPath(const QString &id) { return conversationPath(id) + "/context"; }
}

ChatApi::ChatApi(const QUrl &base)
{
    m_network.setProxy(QNetworkProxy::NoProxy);
    setBaseUrl(base);
}

ChatApi::~ChatApi() { abortRequests(); }

void ChatApi::setBaseUrl(const QUrl &base)
{
    abortRequests();
    m_events.setBaseUrl(base);
}

void ChatApi::abortRequests()
{
    const auto pending = std::exchange(m_replies, {});
    for (auto *reply : pending) {
        reply->disconnect(this);
        reply->abort();
        reply->deleteLater();
    }
}

void ChatApi::send(const QByteArray &method, const QString &path, const QJsonObject &body, Callback done,
                   qsizetype limit, bool allowReplay)
{
    const auto serial = ++m_serial;
    const auto url = m_events.baseUrl().resolved(QUrl(path));
    auto *reply = JsonHttp::send(m_network, this, method, url, body, limit,
        [this, serial, limit, done = std::move(done)](QNetworkReply *reply, const JsonHttp::Response &response) {
            if (!m_replies.contains(reply)) return;
            const auto status = response.status;
            QString error;
            if (response.exceededLimit) error = limit == 128 * 1024
                ? "工具记录响应超过 128 KiB 上限，请重试。" : "对话响应超过 16 MiB 上限，请缩小查询范围。";
            else if (status < 200 || status >= 300) error = "对话请求失败。" +
                response.body.value("error").toObject().value("message").toString("请检查后端连接后刷新。");
            else if (response.networkError != QNetworkReply::NoError || response.invalidJson)
                error = "对话响应不完整，请刷新重试。";
            emit requestFinished(serial, status);
            if (m_replies.remove(reply)) done(response.body, status, error);
        }, allowReplay);
    m_replies.insert(reply);
    emit requestStarted(serial);
}

void ChatApi::listConversations(const QString &before, Callback done)
{
    auto path = conversations + "?limit=20";
    if (!before.isEmpty()) path += "&before=" + QString::fromLatin1(QUrl::toPercentEncoding(before));
    send("GET", path, {}, std::move(done));
}

void ChatApi::getConversation(const QString &id, qint64 before, Callback done)
{
    auto path = conversationPath(id);
    if (before) path += "?before=" + QString::number(before);
    send("GET", path, {}, std::move(done));
}

void ChatApi::createConversation(const QString &repository, Callback done)
{
    QJsonObject body;
    if (!repository.isEmpty()) body["repository_path"] = repository;
    send("POST", conversations, body, std::move(done), detailLimit, false);
}

void ChatApi::renameConversation(const QString &id, const QString &title, Callback done)
{
    send("PATCH", conversationPath(id), {{"title", title}}, std::move(done));
}

void ChatApi::setRepository(const QString &id, const QString &repository, Callback done)
{
    send("PATCH", conversationPath(id), {{"repository_path", repository.isEmpty() ? QJsonValue::Null : QJsonValue(repository)}},
         std::move(done));
}

void ChatApi::deleteConversation(const QString &id, bool stopActive, Callback done)
{
    send("DELETE", conversationPath(id) + (stopActive ? "?stop_active=true" : ""), {}, std::move(done));
}

void ChatApi::submitMessage(const QString &id, const Message &message, Callback done)
{
    send("POST", conversationPath(id) + "/requests",
         {{"request_id", message.requestId}, {"mode", "chat"}, {"prompt", message.prompt}, {"tool_mode", message.toolMode}},
         std::move(done), detailLimit, false);
}

void ChatApi::requestStatus(const QString &id, const QString &rid, Callback done)
{
    send("GET", requestPath(id, rid), {}, std::move(done));
}

void ChatApi::stopRequest(const QString &id, const QString &rid, Callback done)
{
    send("POST", requestPath(id, rid) + "/stop", {}, std::move(done));
}

void ChatApi::requestTools(const QString &id, const QString &rid, Callback done)
{
    send("GET", requestPath(id, rid) + "/mcp-tools", {}, std::move(done), 128 * 1024);
}

void ChatApi::getSummary(const QString &id, Callback done)
{
    send("GET", summaryPath(id), {}, std::move(done));
}

void ChatApi::saveSummary(const QString &id, qint64 revision, const QString &content, Callback done)
{
    send("PATCH", summaryPath(id), {{"revision", revision}, {"content", content}}, std::move(done));
}

void ChatApi::enableSummary(const QString &id, qint64 revision, Callback done)
{
    send("PATCH", summaryPath(id), {{"revision", revision}, {"enabled", true}}, std::move(done));
}

void ChatApi::removeSummary(const QString &id, qint64 revision, Callback done)
{
    send("DELETE", summaryPath(id) + "?revision=" + QString::number(revision), {}, std::move(done));
}

void ChatApi::listMemories(const QString &repository, Callback done)
{
    auto path = memories;
    if (!repository.isEmpty()) path += "?repository_path=" + QString::fromLatin1(QUrl::toPercentEncoding(repository));
    send("GET", path, {}, std::move(done));
}

void ChatApi::saveMemory(const QString &id, const QString &content, const QString &scope, const QString &repository,
                         int revision, const QString &sourceConversation, Callback done)
{
    QJsonObject body{{"content", content}, {"scope", scope}};
    if (scope == "project") body["repository_path"] = repository;
    if (id.isEmpty()) {
        if (!sourceConversation.isEmpty()) body["source_conversation_id"] = sourceConversation;
        send("POST", memories, body, std::move(done));
    } else {
        body["revision"] = revision;
        send("PATCH", memories + '/' + id, body, std::move(done));
    }
}

void ChatApi::removeMemory(const QString &id, Callback done)
{
    send("DELETE", memories + '/' + id, {}, std::move(done));
}
