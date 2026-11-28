#pragma once

#include <QJsonObject>
#include <QProcess>
#include <QTimer>

// One bounded JSON exchange with the Windows launcher over private pipes.
class ConfigHelper : public QObject {
    Q_OBJECT
public:
    ConfigHelper();
    ~ConfigHelper() override;
    bool discover();
    void setCommand(const QString &program, const QStringList &arguments);
    bool available() const { return !m_program.isEmpty(); }
    bool busy() const { return !m_action.isEmpty(); }
    // A request rejected before launch returns a message. An accepted one
    // reports its result through completed or failed.
    QString request(const QJsonObject &body, const QString &configPath);
    void cancel();

signals:
    void completed(const QString &action, const QJsonObject &response);
    void failed(const QString &action, const QString &message);

private:
    void clearInput();
    void finish();
    void fail(const QString &message);
    QProcess m_process;
    QTimer m_timer;
    QString m_program;
    QStringList m_arguments;
    QString m_action;
    QByteArray m_input;
    QByteArray m_output;
};
