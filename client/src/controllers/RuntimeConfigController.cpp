#include "RuntimeConfigController.h"

#include <QCryptographicHash>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QPointer>

RuntimeConfigController::RuntimeConfigController(QObject *parent) : QObject(parent)
{
    connect(&m_helper, &ConfigHelper::completed, this, &RuntimeConfigController::complete);
    connect(&m_helper, &ConfigHelper::failed, this, &RuntimeConfigController::fail);
}

void RuntimeConfigController::setHelperCommand(const QString &program, const QStringList &arguments, const QString &configPath)
{
    if (busy()) return;
    m_helper.setCommand(program, arguments);
    m_configPath = configPath;
    emit changed();
}

void RuntimeConfigController::configureHelper(const QString &configPath)
{
    if (busy()) return;
    if (m_helper.discover()) {
        m_configPath = configPath;
    } else {
        m_loaded = true;
        m_configured = false;
        m_message = "未找到配置辅助入口，请检查开发环境或重新解压发布包。";
    }
    emit changed();
}

void RuntimeConfigController::load() { request("load"); }
void RuntimeConfigController::save(const QVariantMap &fields, const QString &key, const QString &embeddingKey)
{ request("save", fields, key, embeddingKey); }
void RuntimeConfigController::check(const QVariantMap &fields, const QString &key, const QString &embeddingKey,
                                    const QString &capability)
{ request("check", fields, key, embeddingKey, capability); }
void RuntimeConfigController::restart() { request("restart"); }

void RuntimeConfigController::cancel()
{
    m_helper.cancel();
}

void RuntimeConfigController::request(const QString &action, const QVariantMap &fields,
                                      const QString &apiKey, const QString &embeddingKey, const QString &capability)
{
    if (busy()) return;
    if (!available()) configureHelper(m_configPath);
    if (!available()) { m_loaded = true; emit changed(); emit secretsConsumed(); return; }
    QJsonObject body{{"action", action}};
    if (action != "load") body["config_revision"] = m_configRevision;
    if (action == "save" || action == "check") {
        body["fields"] = QJsonObject::fromVariantMap(fields);
        body["api_key"] = apiKey;
        body["embedding_api_key"] = embeddingKey;
    }
    // Compare the draft, revision and credentials without retaining the supplied keys.
    if (action == "check") {
        const auto context = QCryptographicHash::hash(QJsonDocument(body).toJson(QJsonDocument::Compact),
                                                       QCryptographicHash::Sha256);
        if (context != m_checkContext) m_checks.clear();
        m_checkContext = context;
        m_checks.removeIf([&capability](const QVariant &row) {
            const auto kind = row.toMap().value("capability").toString();
            return kind == capability || (capability == "text" && kind == "embedding");
        });
        body["capability"] = capability;
    } else {
        m_checks.clear();
        m_checkContext.clear();
    }
    QPointer<RuntimeConfigController> guard(this);
    const auto message = m_helper.request(body, m_configPath);
    if (!guard) return;
    if (busy()) {
        m_message.clear();
        m_errors.clear();
        emit changed();
    } else if (!message.isEmpty()) {
        m_message = message;
        emit changed();
    }
    if (guard) emit secretsConsumed();
}

void RuntimeConfigController::fail(const QString &action, const QString &message)
{
    m_errors.clear();
    if (action == "load") { m_loaded = true; m_configured = false; }
    m_message = message;
    QPointer<RuntimeConfigController> guard(this);
    emit changed();
    if (guard) emit operationFinished(action, false);
}

void RuntimeConfigController::complete(const QString &action, const QJsonObject &response)
{
    if (response.contains("config_revision")) m_configRevision = response.value("config_revision");
    if (response.value("saved_at").isString()) m_savedAt = response.value("saved_at").toString();
    if (response.value("fields").isObject()) {
        m_fields = response.value("fields").toObject().toVariantMap();
        m_fields.remove("api_key"); m_fields.remove("embedding_api_key");
        emit fieldsChanged();
    }
    if (response.value("configured").isBool()) m_configured = response.value("configured").toBool();
    if (response.value("has_api_key").isBool()) m_hasApiKey = response.value("has_api_key").toBool();
    if (response.value("has_embedding_key").isBool()) m_hasEmbeddingKey = response.value("has_embedding_key").toBool();
    if (response.value("restart_required").isBool()) m_restartRequired = response.value("restart_required").toBool();
    if (response.value("restart_allowed").isBool()) m_restartAllowed = response.value("restart_allowed").toBool();
    if (response.value("active_count").isDouble()) m_activeCount = response.value("active_count").toInt(-1);
    m_message = response.value("notice").toString(); m_errors = response.value("errors").toArray().toVariantList();
    m_warnings = response.value("warnings").toArray().toVariantList();
    if (action == "check") m_checks.append(response.value("checks").toArray().toVariantList());
    if (action == "load" || action == "save") m_loaded = true;
    const auto ok = response.value("ok").toBool();
    QPointer<RuntimeConfigController> guard(this);
    emit changed();
    if (!guard) return;
    emit operationFinished(action, ok);
    if (guard && action == "restart" && ok) emit restartAccepted();
}
