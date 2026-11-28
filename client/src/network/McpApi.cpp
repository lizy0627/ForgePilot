#include "McpApi.h"
#include "BackendConnection.h"

namespace {
QString serverPath(const QString &id)
{
    return "/servers/" + id;
}
}

McpApi::~McpApi()
{
    abort(Scope::Settings);
    abort(Scope::Editor);
    abort(Scope::MissionChoices);
}

QUrl McpApi::baseUrl() const
{
    return m_connection.baseUrl();
}

void McpApi::abort(Scope scope)
{
    auto &active = m_replies[static_cast<size_t>(scope)];
    QSet<QNetworkReply *> replies;
    replies.swap(active);
    for (auto *reply : replies) reply->abort();
}

void McpApi::send(Scope scope, const QByteArray &method, const QString &path, const QJsonObject &body, Callback done)
{
    const auto url = baseUrl().resolved(QUrl("/api/v1/mcp" + path));
    auto &active = m_replies[static_cast<size_t>(scope)];
    auto *reply = JsonHttp::send(m_network, &m_network, method, url, body, 512 * 1024,
        [&active, done = std::move(done)](QNetworkReply *reply, const JsonHttp::Response &response) {
            if (active.remove(reply)) done(response);
        });
    active.insert(reply);
}

void McpApi::listServers(Scope scope, Callback done)
{
    send(scope, "GET", "/servers", {}, std::move(done));
}

void McpApi::getServer(Scope scope, const QString &id, Callback done)
{
    send(scope, "GET", serverPath(id), {}, std::move(done));
}

void McpApi::listPresets(Callback done)
{
    send(Scope::Settings, "GET", "/presets", {}, std::move(done));
}

void McpApi::probe(const QJsonObject &body, Callback done)
{
    send(Scope::Editor, "POST", "/probe", body, std::move(done));
}

void McpApi::save(const QString &id, const QJsonObject &body, Callback done)
{
    send(Scope::Editor, "PUT", serverPath(id), body, std::move(done));
}

void McpApi::test(const QString &id, qint64 revision, Callback done)
{
    send(Scope::Settings, "POST", serverPath(id) + "/test", {{"revision", revision}}, std::move(done));
}

void McpApi::setEnabled(const QString &id, qint64 revision, bool enabled, Callback done)
{
    send(Scope::Settings, "PATCH", serverPath(id), {{"revision", revision}, {"enabled", enabled}}, std::move(done));
}

void McpApi::remove(const QString &id, qint64 revision, Callback done)
{
    send(Scope::Settings, "DELETE", serverPath(id) + "?revision=" + QString::number(revision), {}, std::move(done));
}
