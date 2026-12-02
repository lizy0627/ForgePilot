#pragma once
#include "HttpFixture.h"
#include <QSet>

// The same POST may arrive twice. The fixture's durable state counts by request_id,
// while posts records every attempt that actually crossed the HTTP boundary.
struct ChatAdmissionFixture {
    enum Reply { Accept, Reject, LoseResponse, HoldResponse };
    Reply reply = Accept;
    bool hasConversation = true;
    bool showSecondConversation = false;
    bool detailAvailable = true;
    int creates = 0;
    QList<QJsonObject> posts;
    QSet<QString> accepted;
    QJsonObject lastRequest;
    QJsonArray messages;
    QJsonArray previousMessages;
    Request held;

    QJsonObject detail(const QString &id) const
    {
        QJsonObject body{{"conversation_id", id}, {"title", "聊天 " + id.left(4)}, {"messages", QJsonArray{}}};
        if (id == A) {
            body["messages"] = detailAvailable ? messages : previousMessages;
            if (detailAvailable) body["last_request"] = lastRequest;
        }
        return body;
    }

    bool handle(const Request &request)
    {
        const QByteArray path = "/api/v1/conversations";
        if (request.method == "POST" && request.path == path) {
            ++creates;
            hasConversation = true;
            Source::json(request, detail(A), 201);
        } else if (request.path.startsWith(path + "?")) {
            QJsonArray items;
            if (hasConversation) items.append(detail(A));
            if (showSecondConversation) items.append(detail(B));
            Source::json(request, {{"items", items}, {"total", items.size()}});
        } else if (request.path == path + "/" + A.toUtf8()) {
            Source::json(request, detail(A));
        } else if (request.path == path + "/" + B.toUtf8()) {
            Source::json(request, detail(B));
        } else if (request.method == "POST" && request.path == path + "/" + A.toUtf8() + "/requests") {
            posts.append(request.body);
            if (reply == Reject) {
                Source::json(request, {{"error", QJsonObject{{"code", "llm_config"}, {"message", "问答模型尚未配置。"}}}}, 503);
                return true;
            }
            const auto id = request.body.value("request_id").toString();
            if (!accepted.contains(id)) {
                accepted.insert(id);
                lastRequest = {{"conversation_id", A}, {"request_id", id}, {"status", "completed"}, {"mode", "chat"}};
                messages.append(QJsonObject{{"message_id", messages.size() + 1}, {"request_id", id},
                    {"role", "user"}, {"content", request.body.value("prompt")}});
                messages.append(QJsonObject{{"message_id", messages.size() + 1}, {"request_id", id},
                    {"role", "assistant"}, {"content", "离线回答"}});
            }
            if (reply == HoldResponse) held = request;
            else if (reply == LoseResponse) {
                // Admission has committed. Disconnect mid-response before the client can parse it.
                request.socket->write("HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\nContent-Length: 120\r\nConnection: close\r\n\r\n{");
                request.socket->disconnectFromHost();
            } else {
                detailAvailable = true;
                Source::json(request, lastRequest, 202);
            }
        } else return false;
        return true;
    }
};
