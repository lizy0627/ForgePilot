#include "ConfigHelper.h"

#include <QCoreApplication>
#include <QDir>
#include <QFileInfo>
#include <QJsonDocument>
#include <utility>

namespace {
constexpr qsizetype MaxHelperBytes = 512 * 1024;
}

ConfigHelper::ConfigHelper()
{
    m_timer.setSingleShot(true);
    connect(&m_timer, &QTimer::timeout, this, [this] {
        fail("配置操作超时，请重新读取配置确认结果后重试。");
    });
    connect(&m_process, &QProcess::started, this, [this] {
        if (!busy()) return;
        // Passwords travel only in stdin, never in the command line.
        m_process.write(m_input);
        m_process.closeWriteChannel();
        clearInput();
    });
    connect(&m_process, &QProcess::readyReadStandardOutput, this, [this] {
        const auto data = m_process.readAllStandardOutput();
        if (!busy()) return;
        if (m_output.size() + data.size() > MaxHelperBytes) {
            fail("配置辅助程序响应过大，请检查安装后重试。");
            return;
        }
        m_output += data;
    });
    // Diagnostics can contain credentials and must never reach the UI.
    m_process.setStandardErrorFile(QProcess::nullDevice());
    connect(&m_process, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart && busy()) fail("配置辅助程序无法启动，请检查开发环境或发布包。");
    });
    connect(&m_process, &QProcess::finished, this, [this](int, QProcess::ExitStatus status) {
        if (!busy()) return;
        if (status != QProcess::NormalExit) fail("配置辅助程序已中断；请重新读取当前配置。");
        else finish();
    });
#ifdef Q_OS_WIN
    m_process.setCreateProcessArgumentsModifier([](QProcess::CreateProcessArguments *arguments) {
        arguments->flags |= 0x08000000; // CREATE_NO_WINDOW
    });
#endif
}

ConfigHelper::~ConfigHelper()
{
    clearInput();
    m_process.disconnect(this);
    if (m_process.state() != QProcess::NotRunning) {
        m_process.kill();
        m_process.waitForFinished(1000);
    }
}

void ConfigHelper::clearInput()
{
    m_input.fill('\0');
    m_input.clear();
}

void ConfigHelper::setCommand(const QString &program, const QStringList &arguments)
{
    m_program = program;
    m_arguments = arguments;
}

bool ConfigHelper::discover()
{
    QDir directory(QCoreApplication::applicationDirPath());
    for (int depth = 0; depth < 6; ++depth) {
        const auto frozen = directory.filePath("bin/ForgePilotAgent.exe");
        if (QFileInfo::exists(frozen)) {
            setCommand(frozen, {});
            return true;
        }
        const auto script = directory.filePath("agent/desktop.py");
        const auto python = directory.filePath("agent.venv/Scripts/python.exe");
        if (QFileInfo::exists(script) && QFileInfo::exists(python)) {
            setCommand(python, {"-X", "utf8", "-I", script});
            return true;
        }
        if (!directory.cdUp()) break;
    }
    return false;
}

QString ConfigHelper::request(const QJsonObject &body, const QString &configPath)
{
    if (m_process.state() != QProcess::NotRunning) return "正在结束上一次配置操作，请稍后重试。";
    m_input = QJsonDocument(body).toJson(QJsonDocument::Compact) + '\n';
    if (m_input.size() > MaxHelperBytes) {
        clearInput();
        return "配置内容超过上限，请缩短路径或模型名称。";
    }
    auto arguments = m_arguments;
    arguments << "config-helper";
    if (!configPath.isEmpty()) arguments << "--config" << configPath;
    m_action = body.value("action").toString();
    // A cold start can take 85 seconds, followed by up to 43 seconds of stop cleanup.
    m_timer.start(m_action == "check" || m_action == "restart" ? 180000 : 30000);
    m_process.start(m_program, arguments, QIODevice::ReadWrite);
    return {};
}

void ConfigHelper::cancel()
{
    if (busy()) fail("操作已取消。若保存已开始，请重新读取配置确认最终结果。");
}

void ConfigHelper::fail(const QString &message)
{
    const auto action = std::exchange(m_action, {});
    clearInput();
    m_output.clear();
    m_timer.stop();
    if (m_process.state() != QProcess::NotRunning) m_process.kill();
    emit failed(action, message);
}

void ConfigHelper::finish()
{
    m_timer.stop();
    m_output += m_process.readAllStandardOutput();
    const auto document = QJsonDocument::fromJson(m_output);
    if (m_output.size() > MaxHelperBytes || !document.isObject() || !document.object().value("ok").isBool()) {
        fail("配置辅助程序响应无效，请重新读取当前配置。");
        return;
    }
    m_output.clear();
    const auto action = std::exchange(m_action, {});
    emit completed(action, document.object());
}
