#include "BuildRepairClient.h"
#include "JsonHttp.h"
#include "workbench/MissionProtocol.h"
#include "Protocol.h"
#include <QJsonArray>
#include <QPointer>
#include <QRegularExpression>
#include <QSet>
#include <utility>

namespace {
bool textList(const QJsonValue &value) {
    if (!value.isArray()) return false;
    for (const auto &entry : value.toArray()) if (entry.toString().isEmpty()) return false;
    return true;
}

bool verifiedReport(const QJsonObject &result, const QJsonValue &planHash) {
    static const QRegularExpression commit(QRegularExpression::anchoredPattern("[0-9a-f]{40}|[0-9a-f]{64}"));
    if (result.value("status") != "passed" || result.value("approved_plan_hash") != planHash
        || !commit.match(result.value("head_commit").toString()).hasMatch()
        || !MissionProtocol::validHash(result.value("patch_sha256"))) return false;
    const QStringList phases{"cmake_configure", "cmake_build", "ctest_inventory", "run_tests"};
    const auto commands = result.value("commands").toArray();
    if (commands.size() != phases.size()) return false;
    for (qsizetype i = 0; i < phases.size(); ++i) {
        const auto command = commands[i].toObject();
        if (command.value("phase") != phases[i] || !command.value("executed").toBool()
            || command.value("exit_code") != QJsonValue(0)
            || !MissionProtocol::validId(command.value("log_artifact_id").toString())) return false;
    }
    const auto tests = result.value("tests").toObject();
    const auto names = tests.value("names");
    return textList(names) && !names.toArray().isEmpty() && tests.value("passed").toInteger(-1) == names.toArray().size()
        && tests.value("failed") == QJsonValue(0) && tests.value("skipped") == QJsonValue(0);
}

bool validRecord(const QJsonObject &record, const QString &task) {
    const auto status = record.value("status").toString();
    const auto evidence = record.value("evidence"), result = record.value("result");
    const auto linked = record.value("continued_task_id");
    if (record.value("task_id") != task || !MissionProtocol::validRevision(record.value("revision"))
        || !QSet<QString>{"available","pending","running","interrupted","failed","rejected",
                          "verified","continued","unavailable"}.contains(status)
        || !(evidence.isObject() || ((status == "unavailable" || status == "available") && evidence.isNull()))
        || !textList(record.value("allowed_files")) || !textList(record.value("validation_steps"))
        || !record.value("patch").isString() || !(result.isObject() || result.isNull())
        || !(linked.isNull() || MissionProtocol::validId(linked.toString()))) return false;
    if (status == "continued" && (linked.isNull() || linked == task)) return false;
    if (evidence.isObject()) {
        const auto data = evidence.toObject(), command = data.value("command").toObject();
        const auto hashes = data.value("relevant_file_hashes").toObject();
        if (!data.value("relevant_file_hashes").isObject()) return false;
        for (auto it = hashes.begin(); it != hashes.end(); ++it)
            if (!MissionProtocol::validHash(it.value())) return false;
        if (data.value("summary").toString().isEmpty() || data.value("phase").toString().isEmpty()
            || !MissionProtocol::validCmakeSourceDir(data.value("cmake_source_dir"))
            || data.value("toolchain_profile").toString().isEmpty() || !command.value("executed").isBool()
            || !command.value("output_summary").isString()) return false;
        if (command.value("executed").toBool() && (command.value("executable").toString().isEmpty()
            || !textList(command.value("args")) || command.value("cwd").toString().isEmpty())) return false;
    }
    if ((status == "verified" || status == "continued") && !verifiedReport(result.toObject(), record.value("plan_hash")))
        return false;
    for (const auto key : {"plan_hash", "scope_hash"}) {
        const auto hash = record.value(key);
        if (!MissionProtocol::validHash(hash) && !(hash.isNull() && (status == "available" || status == "unavailable")))
            return false;
    }
    if (status == "pending") {
        const auto paths = record.value("allowed_files").toArray();
        const auto hashes = evidence.toObject().value("relevant_file_hashes").toObject();
        if (record.value("patch").toString().trimmed().isEmpty() || paths.isEmpty()
            || record.value("validation_steps").toArray().isEmpty()) return false;
        for (const auto &path : paths)
            if (!hashes.contains(path.toString())) return false;
    }
    return true;
}

bool allowed(const QString &status, const QString &action) {
    return (action == "propose" && QSet<QString>{"available","pending","failed","rejected"}.contains(status))
        || ((action == "approve" || action == "reject") && status == "pending")
        || (action == "resume" && status == "interrupted")
        || (action == "continue" && status == "verified");
}
}

BuildRepairClient::~BuildRepairClient() {
    if (auto *reply = std::exchange(m_reply, nullptr)) reply->abort();
}
void BuildRepairClient::setContext(const QUrl &backend, const QString &task) {
    if (backend == m_backend && task == m_task) return;
    if (auto *reply = std::exchange(m_reply, nullptr)) reply->abort();
    m_backend = backend; m_task = task; m_record = {}; m_error.clear();
    emit changed();
}
void BuildRepairClient::refresh() { request({}, {}); }
void BuildRepairClient::act(const QString &action, const QVariantMap &reviewed) {
    if (busy()) return;
    if (QJsonObject::fromVariantMap(reviewed) != m_record || m_record.value("task_id") != m_task
        || !allowed(m_record.value("status").toString(), action)) {
        m_error = tr("修复状态已变化，请刷新后重新核对。");
        emit changed();
        return;
    }
    QJsonObject body{{"action", action}, {"expected_revision", m_record.value("revision")}};
    if (action != "propose") {
        body.insert("plan_hash", m_record.value("plan_hash"));
        body.insert("scope_hash", m_record.value("scope_hash"));
    }
    request(action, body);
}
void BuildRepairClient::request(const QString &action, const QJsonObject &body) {
    if (busy() || !Protocol::validBaseUrl(m_backend) || !MissionProtocol::validId(m_task)) return;
    const bool read = action.isEmpty();
    m_error.clear();
    const auto url = MissionProtocol::endpoint(m_backend, "/" + m_task + "/build-repair");
    m_reply = JsonHttp::send(m_network, this, read ? "GET" : "POST", url, body, 64 * 1024 * 1024,
        [this, action](QNetworkReply *reply, const JsonHttp::Response &response) {
            if (reply != m_reply) return;
            m_reply = nullptr;
            if (response.status >= 200 && response.status < 300 && !response.exceededLimit && !response.invalidJson
                && response.networkError == QNetworkReply::NoError && validRecord(response.body, m_task)) {
                m_record = response.body;
            } else {
                const auto code = !response.status || response.networkError == QNetworkReply::OperationCanceledError
                    ? QString("network_error") : MissionProtocol::validError(response.body, m_task)
                    ? response.body.value("error").toObject().value("code").toString() : QString("invalid_response");
                m_error = MissionProtocol::errorMessage(code, response.status);
                m_record = {};
            }
            const auto task = m_task;
            const auto linked = m_record.value("continued_task_id").toString();
            QPointer<BuildRepairClient> guard(this);
            emit changed();
            if (guard && task == m_task && action == "continue" && !linked.isEmpty()) emit continued(linked);
        }, read, true);
    emit changed();
}
