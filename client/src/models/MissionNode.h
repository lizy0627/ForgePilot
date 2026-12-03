#pragma once
#include <QJsonObject>

namespace MissionNode {
inline QString pendingAction(const QJsonObject &node, const QString &legacyHandler = {}) {
    if (node.value("status") != "awaiting_human") return {};
    const auto action = node.value("pending_action");
    if (!action.isUndefined()) return action.toString();

    // Older graph responses omitted pending_action. An explicit null means no action.
    const auto id = node.value("node_id").toString();
    if (node.value("node_type") == "human_gate"
        && (legacyHandler.isEmpty() ? id : legacyHandler) == "execution_approval") return "execution";
    if (id == "implementer" || id.startsWith("repair_")) return "scope_expansion";
    return {};
}
}
