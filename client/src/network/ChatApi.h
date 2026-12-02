#pragma once
#include "ConversationStreamClient.h"
#include <QSet>
#include <functional>

class ChatApi : public QObject {
    Q_OBJECT
public:
    using Callback = std::function<void(const QJsonObject &, int, const QString &)>;
    struct Message {
        QString requestId, prompt, toolMode;
    };

    explicit ChatApi(const QUrl &base);
    ~ChatApi() override;
    void setBaseUrl(const QUrl &base);
    ConversationStreamClient &events() { return m_events; }
    const ConversationStreamClient &events() const { return m_events; }

    void listConversations(const QString &before, Callback done);
    void getConversation(const QString &id, qint64 before, Callback done);
    void createConversation(const QString &repository, Callback done);
    void renameConversation(const QString &id, const QString &title, Callback done);
    void setRepository(const QString &id, const QString &repository, Callback done);
    void deleteConversation(const QString &id, bool stopActive, Callback done);
    void submitMessage(const QString &id, const Message &message, Callback done);
    void requestStatus(const QString &id, const QString &requestId, Callback done);
    void stopRequest(const QString &id, const QString &requestId, Callback done);
    void requestTools(const QString &id, const QString &requestId, Callback done);

    void getSummary(const QString &id, Callback done);
    void saveSummary(const QString &id, qint64 revision, const QString &content, Callback done);
    void enableSummary(const QString &id, qint64 revision, Callback done);
    void removeSummary(const QString &id, qint64 revision, Callback done);
    void listMemories(const QString &repository, Callback done);
    void saveMemory(const QString &id, const QString &content, const QString &scope, const QString &repository,
                    int revision, const QString &sourceConversation, Callback done);
    void removeMemory(const QString &id, Callback done);

signals:
    void requestStarted(quint64 serial);
    void requestFinished(quint64 serial, int status);

private:
    void abortRequests();
    static constexpr qsizetype detailLimit = 16 * 1024 * 1024;
    void send(const QByteArray &method, const QString &path, const QJsonObject &body, Callback done,
              qsizetype limit = detailLimit, bool allowReplay = true);
    ConversationStreamClient m_events;
    QNetworkAccessManager m_network;
    QSet<QNetworkReply *> m_replies;
    quint64 m_serial = 0;
};
