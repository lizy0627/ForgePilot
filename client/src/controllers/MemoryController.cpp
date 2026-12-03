#include "MemoryController.h"
#include "ConversationController.h"
#include "network/Protocol.h"
#include <QJsonArray>
#include <QUrl>
#include <utility>

MemoryController::MemoryController(ConversationController *c, ChatApi &api)
    : QObject(c), m_conversations(c), m_api(api)
{
    connect(c,&ConversationController::changed,this,&MemoryController::synchronize);
    connect(c,&ConversationController::conversationDeleted,this,[this](const QString &){
        ++m_generation; m_pending=0; m_items.clear(); m_summary={}; m_error.clear(); emit changed(); emit scopeChanged();
        if(m_open) refresh();
    });
    synchronize();
}
void MemoryController::synchronize()
{
    const auto base=m_conversations->baseUrl().toString();
    const auto id=m_conversations->conversationId(),project=m_conversations->repositoryPath();
    if(base==m_base && id==m_id && project==m_project) return;
    m_base=base; m_id=id; m_project=project; ++m_generation; m_pending=0; m_busy=false;
    m_items.clear(); m_summary={}; m_error.clear(); emit changed(); emit scopeChanged();
    if(m_open) refresh();
}
void MemoryController::open() { m_open=true; synchronize(); refresh(); }
void MemoryController::close() { m_open=false; }
void MemoryController::refresh()
{
    if(loading() || m_busy) return;
    m_error.clear(); m_pending=m_id.isEmpty()?1:2; const auto generation=++m_generation; emit changed();
    m_api.listMemories(m_project,
        [=,this](const QJsonObject &body,int,const QString &error){
            if(generation!=m_generation) return;
            --m_pending; if(error.isEmpty()) m_items=body.value("items").toArray().toVariantList(); else m_error=error; emit changed();
        });
    if(m_id.isEmpty()) { m_summary={}; return; }
    m_api.getSummary(m_id, [=,this](const QJsonObject &body,int status,const QString &error){
        if(generation!=m_generation) return;
        --m_pending;
        if(error.isEmpty()) m_summary=body;
        else { m_error=error; if(status==404) m_summary={}; }
        emit changed();
    });
}
ChatApi::Callback MemoryController::beginMutation()
{
    if(m_busy || loading()) return {};
    m_busy=true; m_error.clear(); const auto generation=++m_generation; emit changed();
    if (generation != m_generation) return {};
    return [=,this](const QJsonObject &reply,int,const QString &error){
        if(generation!=m_generation) return;
        m_busy=false; m_error=error;
        if(reply.value("error").toObject().value("code").toString()=="api_internal") m_error="记忆操作未完成，请刷新后重试。";
        emit changed();
        if(error.isEmpty()) { emit saved(); refresh(); }
    };
}
void MemoryController::save(const QString &id,const QString &content,const QString &scope,int revision,bool source)
{
    if(scope=="project" && m_project.isEmpty()) { m_error="请先关联项目，再添加当前项目记忆。"; emit changed(); return; }
    if (!id.isEmpty() && !Protocol::validTaskId(id)) return;
    if (auto done = beginMutation())
        m_api.saveMemory(id, content.trimmed(), scope, m_project, revision, source ? m_id : QString{}, std::move(done));
}
void MemoryController::remove(const QString &id)
{
    if (!Protocol::validTaskId(id)) return;
    if (auto done = beginMutation()) m_api.removeMemory(id, std::move(done));
}
void MemoryController::saveSummary(const QString &content)
{
    if(m_id.isEmpty() || m_summary.value("summary").toObject().isEmpty()) return;
    if (auto done = beginMutation())
        m_api.saveSummary(m_id, m_summary.value("revision").toInteger(), content.trimmed(), std::move(done));
}
void MemoryController::removeSummary()
{
    if(m_id.isEmpty() || m_summary.isEmpty()) return;
    if (auto done = beginMutation()) m_api.removeSummary(m_id, m_summary.value("revision").toInteger(), std::move(done));
}
void MemoryController::enableSummary()
{
    if(m_id.isEmpty() || m_summary.isEmpty()) return;
    if (auto done = beginMutation()) m_api.enableSummary(m_id, m_summary.value("revision").toInteger(), std::move(done));
}
