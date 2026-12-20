#include "ChangeReview.h"

#include <QJsonArray>

ChangeReview::ChangeReview(MissionApi *api) : m_api(api)
{
    // The original execution graph may already have closed its event stream.
    m_candidateTimer.setInterval(2000);
    connect(&m_candidateTimer, &QTimer::timeout, this, [this] {
        if (!m_taskRequest && !m_decision) requestIndex(false);
    });
    connect(api, &MissionApi::responseReceived, this,
        [this](quint64 id, const QString &, const QString &task, const QJsonObject &body) {
            received(id, task, body);
        });
    connect(api, &MissionApi::requestError, this,
        [this](quint64 id, const QString &, const QString &, int status, const QString &code, const QString &message) {
            failed(id, status, code, message);
        });
}

int ChangeReview::taskChangeCount() const
{
    return m_taskIndex.contains("files") ? m_taskIndex.value("files").toArray().size() : -1;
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
    m_decision = 0;
    m_revising = false;
    m_decisionError.clear();
    m_candidateTimer.stop();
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
    if (!nodeScope) m_lastTaskRead = request;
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
    const auto selectedPath = path();
    resetSelection();
    m_active = true;
    m_node = node;
    m_attempt = node.isEmpty() ? 0 : attempt;
    // Keep the selected file when switching from an attempt to the task baseline.
    if (!selectedPath.isEmpty()) m_file.insert("path", selectedPath);
    if (node.isEmpty() && !m_taskIndex.isEmpty()) applyIndex(m_taskIndex);
    if (!node.isEmpty() || !m_taskRequest) requestIndex(!node.isEmpty());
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
    const bool sameComparison = m_version == version;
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
    const bool sameContent = selected.value("path") == m_file.value("path")
        && selected.value("change_type") == m_file.value("change_type")
        && selected.value("before_sha256") == m_file.value("before_sha256")
        && selected.value("after_sha256") == m_file.value("after_sha256");
    // Keep an in-flight read for the same two hashes. A stream of writes to
    // another path must not continually cancel the selected file's response.
    const bool needDetail = !selected.isEmpty() && !m_fileRequest && m_availability != "full"
        && (!sameComparison || m_availability.isEmpty());
    if (!sameContent || needDetail) loadFile(selected);
    else m_file = selected;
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
    const bool accepted = id == m_decision && m_revising;
    if (accepted) m_revising = false;
    if (id == m_decision && id < m_lastTaskRead) {
        // A writer refreshed the index during a decision. Reconcile the receipt
        // with the latest bytes instead of reviving an older kept version.
        m_decision = 0;
        requestIndex(false);
        emit submissionChanged();
    } else if (id == m_taskRequest || id == m_decision) {
        const bool decision = id == m_decision;
        const auto previous = candidateStatus();
        const auto previousId = candidateId();
        if (decision) {
            m_api->abortRequest(m_taskRequest);
            m_decision = 0;
        }
        m_taskRequest = 0;
        m_taskIndex = body;
        const auto status = candidateStatus();
        if (undoBusy() || status == "editing" || status == "validating" || (status == "applying" && !undoPending()))
            m_candidateTimer.start();
        else m_candidateTimer.stop();
        if (m_active && m_node.isEmpty()) applyIndex(body);
        // Writers and approvals outside the original graph need a fresh snapshot
        // even when discovered on reopen. Keeping a file only changes its badge.
        const bool started = previous.isEmpty() && (status == "editing" || status == "awaiting_scope");
        const bool replaced = (status == "ready" || status == "awaiting_scope") && previousId != candidateId();
        if (started || (!previous.isEmpty() && (previous != status || replaced)))
            emit refreshMission();
        if (decision) emit submissionChanged();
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
        } else if (body.value("availability") != "full" && body.value("comparison_id") != m_version) {
            // The latest checkpoint may now have full text for these hashes.
            loadFile(m_file);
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
    if (accepted) emit revisionAccepted();
    emit changed();
}

QString ChangeReview::decisionVersion(bool all) const
{
    return all ? candidateId() : fileVersion();
}

void ChangeReview::decide(const QString &action, bool all, const QString &version)
{
    if (!m_active || !m_node.isEmpty()) return;
    const bool allowed = (action == "keep" && canKeep() && !undoPending()) || (action == "undo" && canUndo());
    if (!allowed) return;
    if (version.isEmpty() || version != decisionVersion(all)) {
        m_decisionError = tr("候选内容已变化，请核对刷新后的变更。");
        emit changed();
        return;
    }
    QJsonObject body{{"action", action}};
    if (all) {
        body.insert("candidate_id", version);
    } else {
        if (undoPending() || path().isEmpty() || m_availability.isEmpty()) return;
        body.insert("path", path());
        body.insert("version_id", version);
    }
    m_decisionError.clear();
    m_decision = m_api->decideChanges(m_task, body);
    emit submissionChanged();
    emit changed();
}

bool ChangeReview::canRevise() const
{
    return !m_decision && m_active && m_node.isEmpty() && m_availability == "full"
        && changeType() != "deleted" && m_taskIndex.value("can_revise").toBool();
}

void ChangeReview::revise(const QString &candidate, const QString &version, const QString &file,
                          int startLine, int startColumn, int endLine, int endColumn, const QString &requirement)
{
    if (!canRevise()) return;
    if (candidate != candidateId() || version != fileVersion() || file != path()) {
        m_decisionError = tr("候选内容已变化，请在新版中重新选择代码。");
        emit changed();
        return;
    }
    m_decisionError.clear();
    m_revising = true;
    m_decision = m_api->reviseChanges(m_task, {
        {"candidate_id", candidate}, {"version_id", version}, {"path", file},
        {"start_line", startLine}, {"start_column", startColumn}, {"end_line", endLine},
        {"end_column", endColumn}, {"requirement", requirement}
    });
    emit submissionChanged();
    emit changed();
}

void ChangeReview::revalidate()
{
    const auto status = candidateStatus();
    if (m_decision || !m_active || !m_node.isEmpty()
        || (status != "failed" && status != "interrupted" && status != "edit_failed")) return;
    m_decisionError.clear();
    m_decision = m_api->revalidateChanges(m_task, decisionVersion(true));
    emit submissionChanged();
    emit changed();
}

void ChangeReview::failed(quint64 id, int status, const QString &code, const QString &message)
{
    const bool indexRead = id == m_taskRequest || id == m_nodeRequest;
    if (id == m_decision) {
        m_decision = 0;
        m_revising = false;
        m_decisionError = status == 409 ? tr("候选内容或任务状态已变化，请核对刷新后的变更。") : message;
        // A dropped reply can follow a successful write. Read actual state and never replay the POST.
        m_taskIndex = {{"candidate_status", "unavailable"}};
        requestIndex(false);
        emit refreshMission();
        emit submissionChanged();
        emit changed();
        return;
    } else if (id == m_taskRequest) {
        m_taskRequest = 0;
        // A read failure must not fall back to the original graph's delivery summary.
        m_taskIndex = {{"candidate_status", "unavailable"}};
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
    // A lost index read says nothing about the displayed file's hashes.
    // applyIndex will replace the rows on reconnect if either side changed.
    if (!indexRead || (code != "network_error" && status < 500))
        clearDetail();
    emit changed();
}
