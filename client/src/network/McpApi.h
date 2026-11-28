#pragma once
#include "JsonHttp.h"
#include <QSet>
#include <array>

class BackendConnection;

class McpApi {
public:
    enum class Scope { Settings, Editor, MissionChoices };
    using Callback = std::function<void(const JsonHttp::Response &)>;

    explicit McpApi(const BackendConnection &connection) : m_connection(connection) {}
    ~McpApi();
    QUrl baseUrl() const;
    void abort(Scope scope);
    void listServers(Scope scope, Callback done);
    void getServer(Scope scope, const QString &id, Callback done);
    void listPresets(Callback done);
    void probe(const QJsonObject &body, Callback done);
    void save(const QString &id, const QJsonObject &body, Callback done);
    void test(const QString &id, qint64 revision, Callback done);
    void setEnabled(const QString &id, qint64 revision, bool enabled, Callback done);
    void remove(const QString &id, qint64 revision, Callback done);
private:
    void send(Scope scope, const QByteArray &method, const QString &path, const QJsonObject &body, Callback done);
    const BackendConnection &m_connection;
    std::array<QSet<QNetworkReply *>, 3> m_replies;
    QNetworkAccessManager m_network;
};
