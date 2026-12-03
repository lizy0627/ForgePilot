#include "RagController.h"
#include "network/Protocol.h"
#include <QJsonDocument>
#include <QRegularExpression>
#include <QSet>
#include <QUrl>

RagController::RagController(QObject *parent) : QObject(parent)
{
    m_recover.setSingleShot(true);
    m_poll.setInterval(5000);
    connect(&m_recover, &QTimer::timeout, this, &RagController::refresh);
    connect(&m_poll, &QTimer::timeout, this, &RagController::refresh);
}

RagController::~RagController()
{
    ++m_generation;
    if (m_request) m_request->abort();
    stopEvents();
}

void RagController::setError(const QString &message)
{
    if (m_error == message) return;
    m_error = message;
    emit errorChanged();
}

void RagController::clearError() { setError({}); }

void RagController::setUseForTasks(bool enabled)
{
    if (m_useForTasks == enabled) return;
    m_useForTasks = enabled;
    emit useForTasksChanged();
}

void RagController::reset()
{
    ++m_generation;
    if (m_request) {
        m_request->abort();
        m_request = nullptr;
    }
    stopEvents();
    m_recover.stop(); m_poll.stop();
    m_repositoryId.clear(); m_operationId.clear(); m_revision = 0;
    m_enabled = m_available = m_reachable = m_running = m_statusReadFailed = false; m_status = "disabled";
    m_statusErrorCode.clear();
    m_fileCount = m_chunks = m_dirty = m_failedFiles = m_total = m_processed = 0;
    m_lastIndexed.clear(); setError({}); emit changed();
}

void RagController::setBaseUrl(const QUrl &url)
{
    if (url == baseUrl() || !Protocol::validBaseUrl(url)) return;
    m_api.setBaseUrl(url); reset();
    updatePolling();
    refresh();
}

void RagController::setRepositoryPath(const QString &path)
{
    if (path == m_repository) return;
    m_repository = path; reset();
    updatePolling();
    refresh();
}

void RagController::openSettings(const QString &repository)
{
    m_settingsOpen = true;
    if (repository != m_repository) {
        setRepositoryPath(repository);
    } else {
        updatePolling();
        refresh();
    }
}

void RagController::closeSettings()
{
    m_settingsOpen = false;
    updatePolling();
}

void RagController::updatePolling()
{
    if (m_repository.isEmpty() || (!m_settingsOpen && !m_running)) {
        m_poll.stop();
        m_recover.stop();
    } else if (!m_poll.isActive()) {
        m_poll.start();
    }
}

void RagController::refresh()
{
    if (m_repository.isEmpty() || busy()) return;
    track(m_api.status(m_repository, onStatus(true)));
}

void RagController::buildIndex()
{
    if (m_repository.isEmpty() || busy() || m_running) return;
    track(m_api.buildIndex(m_repository, onStatus()));
}

void RagController::cancelIndex()
{
    if (m_repository.isEmpty() || busy() || !m_running) return;
    track(m_api.cancelIndex(m_repository, onStatus()));
}

void RagController::deleteIndex()
{
    if (m_repository.isEmpty() || busy() || m_running) return;
    track(m_api.deleteIndex(m_repository, onStatus()));
}

void RagController::track(QNetworkReply *reply)
{
    m_request = reply;
    clearError();
    emit changed();
}

RagApi::Callback RagController::onStatus(bool statusRead)
{
    const auto generation = m_generation;
    return [this, generation, statusRead](QNetworkReply *completed, const JsonHttp::Response &response) {
        if (generation != m_generation || completed != m_request) return;
        m_request = nullptr;
        const auto error = response.body.value("error").toObject();
        if (response.exceededLimit || response.invalidJson || response.status < 200
                || response.status >= 300 || response.networkError != QNetworkReply::NoError) {
            m_reachable = response.status > 0;
            if (statusRead) m_statusReadFailed = true;
            const auto code = error.value("code").toString("network_error");
            const auto message = error.value("message").toString("代码索引请求失败，请刷新后重试。");
            setError(code + "：" + message);
            if (generation != m_generation) return;
            if (m_running || !m_reachable) scheduleRecovery();
            emit changed();
            return;
        }
        m_reachable = true;
        if (!applyStatus(response.body)) {
            if (generation != m_generation) return;
            if (statusRead) m_statusReadFailed = true;
            emit changed();
            return;
        }
        m_statusReadFailed = false;
        if (m_running) openEvents();
        else { m_recover.stop(); stopEvents(); }
        emit changed();
    };
}

bool RagController::applyStatus(const QJsonObject &body)
{
    static const QRegularExpression repositoryId("^[0-9a-f]{64}$");
    static const QRegularExpression operationId("^[0-9a-f]{32}$");
    static const QSet<QString> statuses{"disabled","unavailable","empty","pending","indexing",
        "cancelling","ready","degraded","failed","cancelled"};
    const auto id = body.value("repository_id").toString();
    const auto operation = body.value("operation_id");
    const auto indexedAt = body.value("last_indexed_at");
    const auto statusError = body.value("error_code");
    const auto status = body.value("status").toString();
    const auto revision = body.value("revision").toInteger(-1);
    const auto integer = [&body](const char *name) {
        const auto value = body.value(QLatin1String(name));
        return value.isDouble() && value.toInteger(-1) >= 0;
    };
    if (!repositoryId.match(id).hasMatch() || !statuses.contains(status)
            || (!operation.isNull() && (!operation.isString()
                || !operationId.match(operation.toString()).hasMatch()))
            || !body.value("enabled").isBool() || !body.value("available").isBool()
            || !body.value("running").isBool() || revision < 0
            || (!indexedAt.isNull() && !indexedAt.isString())
            || (!statusError.isNull() && (!statusError.isString()
                || statusError.toString().size() > 128))
            || !integer("file_count") || !integer("chunks") || !integer("dirty_file_count")
            || !integer("failed_file_count") || !integer("total_files") || !integer("processed")) {
        setError("代码索引状态响应格式无效。");
        return false;
    }
    const auto nextOperation = operation.toString();
    if (id == m_repositoryId && !nextOperation.isEmpty() && nextOperation == m_operationId
            && revision < m_revision)
        return true; // A poll that started before a newer SSE snapshot must not regress the UI.
    if (!m_operationId.isEmpty() && nextOperation != m_operationId) stopEvents();
    m_repositoryId = id; m_operationId = operation.toString(); m_status = status;
    m_enabled = body.value("enabled").toBool(); m_available = body.value("available").toBool();
    m_running = body.value("running").toBool(); m_revision = revision;
    m_fileCount = body.value("file_count").toInt(); m_chunks = body.value("chunks").toInt();
    m_dirty = body.value("dirty_file_count").toInt();
    m_failedFiles = body.value("failed_file_count").toInt();
    m_total = body.value("total_files").toInt(); m_processed = body.value("processed").toInt();
    m_lastIndexed = indexedAt.toString();
    m_statusErrorCode = statusError.toString();
    updatePolling();
    return true;
}

void RagController::stopEvents()
{
    m_parser.reset();
    if (!m_stream) return;
    auto *reply = m_stream.data(); m_stream = nullptr;
    reply->disconnect(this); reply->abort(); reply->deleteLater();
}

void RagController::scheduleRecovery()
{
    if (m_poll.isActive() && !m_recover.isActive()) m_recover.start(1000);
}

void RagController::openEvents()
{
    if (!m_running || m_repository.isEmpty() || m_stream) return;
    m_parser.reset();
    auto *reply = m_api.openEvents(m_repository, m_operationId, m_revision);
    m_stream = reply;
    const auto generation = m_generation;
    connect(reply, &QIODevice::readyRead, this, [this, reply, generation] { readEvents(reply, generation); });
    connect(reply, &QNetworkReply::finished, this, [this, reply, generation] {
        if (generation != m_generation || reply != m_stream) return;
        readEvents(reply, generation);
        if (generation != m_generation || reply != m_stream) return;
        m_stream = nullptr; reply->deleteLater();
        if (m_running) {
            scheduleRecovery();
            setError("代码索引进度连接中断，正在重新连接。");
        }
    });
}

void RagController::readEvents(QNetworkReply *reply, quint64 generation)
{
    if (generation != m_generation || reply != m_stream) return;
    if (reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt() != 200) return;
    const auto frames = m_parser.feed(reply->readAll());
    if (!m_parser.error().isEmpty()) {
        stopEvents(); scheduleRecovery();
        setError("代码索引进度流格式无效，正在通过状态查询恢复。");
        return;
    }
    for (const auto &frame : frames) {
        if (frame.event != "rag_index_progress") continue;
        QJsonParseError error;
        const auto document = QJsonDocument::fromJson(frame.data, &error);
        const auto body = document.object();
        const auto operation = body.value("operation_id").toString();
        const auto revision = body.value("revision").toInteger(-1);
        const auto expectedId = operation + ':' + QString::number(revision);
        if (error.error != QJsonParseError::NoError || !document.isObject()
                || operation.isEmpty() || operation != m_operationId || frame.id != expectedId) {
            stopEvents(); scheduleRecovery();
            if (m_error.isEmpty()) setError("代码索引进度响应格式无效，正在通过状态查询恢复。");
            return;
        }
        if (revision <= m_revision) continue;
        if (!applyStatus(body)) {
            if (generation == m_generation) { stopEvents(); scheduleRecovery(); }
            return;
        }
        if (!m_running) stopEvents();
        emit changed();
        if (generation != m_generation || reply != m_stream) return;
    }
}
