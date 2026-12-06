#include "ChangeReview.h"

#include <QJsonArray>

ChangeReview::ChangeReview(MissionApi *api) : m_api(api)
{
    connect(api, &MissionApi::responseReceived, this,
        [this](quint64 id, const QString &, const QString &task, const QJsonObject &body) {
            received(id, task, body);
        });
    connect(api, &MissionApi::requestError, this,
        [this](quint64 id, const QString &, const QString &, int, const QString &code, const QString &message) {
            failed(id, code, message);
        });
}

int ChangeReview::taskChangeCount() const
{
    return m_taskIndex.isEmpty() ? -1 : m_taskIndex.value("files").toArray().size();
}

bool ChangeReview::loading() const
{
    return m_fileRequest || (m_active && m_version.isEmpty() && (m_node.isEmpty() ? m_taskRequest : m_nodeRequest));
}

void ChangeReview::clearDetail()
{
    m_availability.clear();
    m_patch.clear();
    m_rows.setTexts({}, {});
}

void ChangeReview::resetSelection()
{
    m_api->abortRequest(m_nodeRequest);
    m_api->abortRequest(m_fileRequest);
    m_nodeRequest = m_fileRequest = 0;
    m_node.clear();
    m_attempt = 0;
    m_files.clear();
    m_file.clear();
    m_version.clear();
    m_error.clear();
    clearDetail();
}

void ChangeReview::setTask(const QString &task)
{
    if (m_task == task) return;
    m_api->abortRequest(m_taskRequest);
    m_taskRequest = 0;
    m_taskIndex = {};
    m_task = task;
    m_active = false;
    resetSelection();
    emit changed();
}

void ChangeReview::requestIndex(bool nodeScope)
{
    auto &request = nodeScope ? m_nodeRequest : m_taskRequest;
    m_api->abortRequest(request);
    request = m_api->getChangeFiles(m_task, nodeScope ? m_node : QString{}, nodeScope ? m_attempt : 0);
}

void ChangeReview::fileChanged(const QString &node, int attempt, const QString &path, const QJsonValue &afterHash)
{
    const bool currentAttempt = m_node == node && m_attempt == attempt;
    if (m_fileRequest && (m_node.isEmpty() || currentAttempt) && path == this->path()
        && afterHash.toVariant() != m_file.value("after_sha256")) {
        // The old detail can arrive before the replacement index does.
        m_api->abortRequest(m_fileRequest);
        m_fileRequest = 0;
    }
    requestIndex(false);
    if (m_active && currentAttempt)
        requestIndex(true);
}

void ChangeReview::refresh(const QJsonArray &nodes)
{
    if (m_task.isEmpty()) return;
    requestIndex(false);
    if (!m_active || m_node.isEmpty()) return;
    int attempt = 0;
    for (const auto &entry : nodes) {
        const auto node = entry.toObject();
        if (node.value("node_id").toString() == m_node) {
            // Recovery keeps the rolled-back attempt available in history.
            // A ready writer has no current writes until claimed again.
            if (node.value("status").toString() != "ready")
                attempt = node.value("attempt").toInt();
            break;
        }
    }
    if (attempt == m_attempt) {
        if (attempt) requestIndex(true);
        return;
    }
    // A pinned writer follows its current attempt. Retain its path as a
    // selection preference until the new attempt's index arrives.
    m_attempt = attempt;
    m_api->abortRequest(m_nodeRequest);
    m_api->abortRequest(m_fileRequest);
    m_nodeRequest = m_fileRequest = 0;
    m_version.clear();
    m_files.clear();
    m_error.clear();
    m_file = attempt ? QVariantMap{{"path", path()}} : QVariantMap{};
    if (attempt) requestIndex(true);
    clearDetail();
    emit changed();
}

void ChangeReview::open(const QString &node, int attempt)
{
    if (m_task.isEmpty()) return;
    resetSelection();
    m_active = true;
    m_node = node;
    m_attempt = node.isEmpty() ? 0 : attempt;
    if (node.isEmpty() && !m_taskIndex.isEmpty()) applyIndex(m_taskIndex);
    else if (!node.isEmpty() || !m_taskRequest) requestIndex(!node.isEmpty());
    emit changed();
}

void ChangeReview::close()
{
    if (!m_active) return;
    m_active = false;
    resetSelection();
    emit changed();
}

void ChangeReview::applyIndex(const QJsonObject &index)
{
    const auto version = index.value("comparison_id").toString();
    if (m_version == version && (!m_availability.isEmpty() || m_fileRequest || m_file.isEmpty())) {
        m_error.clear();
        return;
    }
    m_version = version;
    m_error.clear();
    m_files = index.value("files").toArray().toVariantList();
    QVariantMap selected = m_files.value(0).toMap();
    for (const auto &item : m_files) {
        const auto file = item.toMap();
        if (file.value("path") == m_file.value("path")) {
            selected = file;
            break;
        }
    }
    // The comparison ID covers the entire index. Another path can change it
    // while both hashes of the file on screen still match its loaded text.
    if (selected != m_file || (!m_fileRequest && m_availability != "full"))
        loadFile(selected);
}

void ChangeReview::loadFile(const QVariantMap &file)
{
    m_api->abortRequest(m_fileRequest);
    const bool sameFile = file == m_file;
    m_file = file;
    m_error.clear();
    m_fileRequest = file.isEmpty() ? 0 : m_api->getChangeFile(m_task, m_node, m_attempt, path(), m_version);
    // A new comparison can include changes to other paths. Keep the visible rows
    // when the selected file still has the same two hashes.
    if (!sameFile) clearDetail();
}

void ChangeReview::selectFile(const QString &path)
{
    if (!m_active || (path == this->path() && m_error.isEmpty())) return;
    for (const auto &item : m_files) {
        const auto file = item.toMap();
        if (file.value("path").toString() == path) {
            loadFile(file);
            emit changed();
            return;
        }
    }
}

void ChangeReview::received(quint64 id, const QString &task, const QJsonObject &body)
{
    if (task != m_task) return;
    if (id == m_taskRequest) {
        m_taskRequest = 0;
        m_taskIndex = body;
        if (m_active && m_node.isEmpty()) applyIndex(body);
    } else if (id == m_nodeRequest) {
        m_nodeRequest = 0;
        applyIndex(body);
    } else if (id == m_fileRequest) {
        m_fileRequest = 0;
        const auto before = body.value("before").toObject();
        const auto after = body.value("after").toObject();
        if (before.value("sha256").toVariant() != m_file.value("before_sha256")
            || after.value("sha256").toVariant() != m_file.value("after_sha256")
            || body.value("change_type").toString() != changeType()) {
            m_error = tr("文件版本与变更列表不一致，请重新打开代码变更。");
            clearDetail();
        } else {
            const auto availability = body.value("availability").toString();
            const bool populate = availability == "full" && m_availability != "full";
            m_availability = availability;
            m_patch = body.value("unified_diff").toString();
            m_error.clear();
            if (populate) m_rows.setTexts(before.value("text").toString(), after.value("text").toString());
            else if (availability != "full") m_rows.setTexts({}, {});
        }
    } else return;
    emit changed();
}

void ChangeReview::failed(quint64 id, const QString &code, const QString &message)
{
    if (id == m_taskRequest) {
        m_taskRequest = 0;
        m_taskIndex = {};
        if (!m_active || !m_node.isEmpty()) { emit changed(); return; }
    } else if (id == m_nodeRequest) {
        m_nodeRequest = 0;
    } else if (id == m_fileRequest) {
        m_fileRequest = 0;
        if (code == "comparison_changed") {
            requestIndex(!m_node.isEmpty());
            m_error = tr("文件版本已变化，正在刷新变更列表。");
            emit changed();
            return;
        }
    } else return;
    m_error = message;
    clearDetail();
    emit changed();
}
