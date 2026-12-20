#include "DeliveryController.h"
#include "network/MissionProtocol.h"
#include <QRegularExpression>

DeliveryController::DeliveryController(MissionApi *api, QObject *parent) : QObject(parent), m_api(api)
{
    connect(api, &MissionApi::responseReceived, this,
        [this](quint64 request, const QString &, const QString &task, const QJsonObject &body) {
        if (request != m_request || task != m_mission.value("task_id").toString()) return;
        const auto current = continuation();
        m_request = 0; m_enabled = false;
        const auto mission = body.value("mission").toObject();
        if (m_confirming) { m_result = body.value("delivery").toObject(); m_preview = {}; m_previewRevision = 0; }
        else { m_preview = body.value("delivery").toObject(); m_previewRevision = mission.value("current_revision").toInteger(); }
        // Invalidate the coordinator's snapshot before any availability notification.
        emit snapshotReceived(mission);
        if (current()) emit changed();
    });
    connect(api, &MissionApi::requestError, this,
        [this](quint64 request, const QString &, const QString &, int status, const QString &code, const QString &) {
        if (request != m_request) return;
        const auto current = continuation();
        m_request = 0; m_enabled = false; m_preview = {}; m_previewRevision = 0;
        if (m_mode == "recover" && !m_confirming && code == "delivery_recovery")
            m_error = "当前工作区没有待核验的中断合并。";
        else m_error = MissionProtocol::errorMessage(code, status);
        emit refreshRequired();
        if (current()) emit changed();
    });
}
DeliveryController::~DeliveryController() { if (m_api) m_api->abortRequest(m_request); }
std::function<bool()> DeliveryController::continuation()
{
    QPointer<DeliveryController> guard(this); const auto generation = m_generation;
    return [guard, generation] { return guard && guard->m_generation == generation; };
}
void DeliveryController::clear()
{
    ++m_generation;
    m_request = 0; m_enabled = false; m_mission = {}; m_preview = {}; m_result = {};
    m_candidateStatus.clear(); m_candidateId.clear();
    m_previewRevision = 0; m_mode.clear(); m_target.clear(); m_error.clear(); emit changed();
}
void DeliveryController::invalidatePreview()
{
    if (m_preview.isEmpty() && m_previewRevision == 0) return;
    m_preview = {}; m_previewRevision = 0; emit changed();
}
void DeliveryController::invalidatePreviewBefore(qint64 revision)
{ if (revision > m_previewRevision) invalidatePreview(); }
void DeliveryController::setMission(const QJsonObject &mission)
{
    ++m_generation;
    if (mission.value("task_id") != m_mission.value("task_id")) {
        m_request = 0; m_enabled = false; m_preview = {}; m_result = {};
        m_previewRevision = 0; m_mode.clear(); m_target.clear(); m_error.clear();
    }
    if (mission.value("current_revision").toInteger() != m_previewRevision) { m_preview = {}; m_previewRevision = 0; }
    m_mission = mission; emit changed();
}
void DeliveryController::setEnabled(bool enabled)
{ if (m_enabled != enabled) { m_enabled = enabled; emit changed(); } }
void DeliveryController::setCandidate(const QString &status, const QString &id)
{
    if (m_candidateStatus == status && m_candidateId == id) return;
    m_candidateStatus = status;
    m_candidateId = id;
    // Discard a late preview reply as well as an already displayed token.
    // A submitted confirmation still needs its actual delivery receipt.
    if (!m_confirming) m_request = 0;
    if (m_preview.isEmpty()) emit changed();
    else invalidatePreview();
}
bool DeliveryController::canPreview() const
{
    return m_api && m_enabled && !busy() && !m_mission.isEmpty()
        && !m_candidateStatus.isEmpty() && m_candidateStatus != "unavailable"
        && (!m_mission.value("recovery_required").toBool() || hasRevisedCandidate());
}
bool DeliveryController::hasRevisedCandidate() const
{
    return !m_candidateStatus.isEmpty() && m_candidateStatus != "original" && m_candidateStatus != "unavailable";
}
bool DeliveryController::candidateValidated() const
{
    return m_candidateStatus == "ready" || (m_mission.value("status") == "succeeded"
        && m_candidateStatus == "original");
}
bool DeliveryController::canConfirm() const
{
    static const QRegularExpression hash("^[0-9a-f]{64}$");
    if (m_mode == "recover" && m_preview.value("outcome") != "completed" && m_preview.value("outcome") != "restored") return false;
    return canPreview() && (m_mode == "abandon" || candidateValidated())
        && !m_mode.isEmpty() && m_previewRevision == m_mission.value("current_revision").toInteger()
        && hash.match(m_preview.value("token").toString()).hasMatch()
        && m_preview.value("task_id") == m_mission.value("task_id");
}
QString DeliveryController::abandonBlockReason() const
{
    if (m_candidateStatus == "awaiting_scope")
        return tr("请先批准或拒绝扩围申请。");
    if (m_candidateStatus == "validating" || m_candidateStatus == "applying" || m_candidateStatus == "editing")
        return tr("候选处理结束后可放弃工作区。");
    if (!m_mission.isEmpty() && !hasRevisedCandidate() && !MissionProtocol::terminal(m_mission.value("status").toString()))
        return MissionProtocol::errorMessage("mission_cancel_required", 409);
    return {};
}
// Keep the selected operation visible while its preview or confirmation is in flight.
QString DeliveryController::previewMode() const
{ return busy() || !m_preview.isEmpty() ? m_mode : QString{}; }
QString DeliveryController::previewTarget() const
{ return busy() || !m_preview.isEmpty() ? m_target : QString{}; }
void DeliveryController::prepare(const QString &mode, const QString &targetBranch)
{
    const QStringList modes{"squash", "keep_branch", "patch", "bundle", "abandon", "recover"};
    if (mode == "abandon" && !abandonBlockReason().isEmpty()) {
        m_error = abandonBlockReason(); emit changed(); return;
    }
    if (!canPreview() || !modes.contains(mode) || (mode != "abandon" && !candidateValidated())) {
        m_error = "当前任务不可执行所选交付操作，请刷新任务状态。"; emit changed(); return;
    }
    m_preview = {}; m_previewRevision = 0; m_result = {}; m_mode = mode;
    m_target = mode == "recover" ? QString{} : targetBranch; m_error.clear(); m_confirming = false;
    m_request = m_api->deliverMission(m_mission.value("task_id").toString(),
        m_mission.value("current_revision").toInteger(), m_mode, m_target);
    emit changed();
}
void DeliveryController::confirm()
{
    if (!canConfirm()) { m_error = "交付预览已失效，请重新预览后确认。"; emit changed(); return; }
    m_confirming = true; m_error.clear();
    m_request = m_api->deliverMission(m_mission.value("task_id").toString(),
        m_mission.value("current_revision").toInteger(), m_mode, m_target, m_preview.value("token").toString());
    m_preview = {}; m_previewRevision = 0; emit changed();
}
