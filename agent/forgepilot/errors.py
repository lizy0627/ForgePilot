"""Safe, stable diagnostics. Never include raw transport/process exceptions."""


class ForgePilotError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def node_failure_reason(error: ForgePilotError, *, action="分析") -> str:
    """Explain known node failures without exposing provider or tool payloads."""
    if error.code == "llm_budget":
        reasons = {
            "Agent model call budget exhausted": f"模型调用次数已耗尽，{action}尚未生成合格结果。",
            "Agent tool budget exhausted": f"工具调用次数已耗尽，{action}尚未生成合格结果。",
            "Agent time budget exhausted": f"{action}已超出允许时间，尚未生成合格结果。",
            "Agent time budget exhausted during tools": f"{action}执行工具时超出允许时间。",
            "Implementation tool time budget exhausted": "实现执行工具时超出允许时间。",
            "Restarted analysis requires a new task budget": "分析重启后无法确认剩余预算，请创建新任务。",
            "Restart cannot replenish an unknown implementation budget": "实现重启后无法确认剩余预算，请创建新任务。",
            "Restart cannot replenish Reviewer budget": "评审重启后无法确认剩余预算，请创建新任务。",
            "Budget exceeds AgentDefinition limits": f"{action}预算超过节点允许的上限。",
            "Paused writer budget is invalid": "暂停任务保存的实现预算无效。",
        }
        return reasons.get(error.message, f"{action}预算校验未通过，尚未生成合格结果。")
    if error.code == "validation_infrastructure":
        return {
            "Execution baseline CMake/CTest inventory could not be captured": "无法采集已有项目的构建或测试基线。",
            "Configured validation tool is unavailable": "配置的构建或测试工具不可用，无法完成验证。",
            "Protected Oracle is not configured": "任务要求的受保护验收测试尚未配置。",
            "Protected Oracle is unavailable": "任务要求的受保护验收测试不可用。",
            "Isolated validation process failed before producing a trustworthy result": "隔离构建或测试进程未能产生可信的验证结果。",
        }.get(error.message, "构建或测试环境不可用，无法完成验证。")
    if error.code == "validation_integrity":
        if error.message == "New CMake control flow may bypass existing test registration":
            return "新增 CMake 控制流可能绕过测试注册，已阻止写入；请使用无条件的构建目标和测试注册。"
        if error.message in {"Adding skip, failure suppression or compiler/test bypass is forbidden",
                             "Adding test/error suppression is forbidden"}:
            return "变更包含跳过测试、抑制失败或绕过编译及测试的设置，已阻止写入。"
        if error.message in {"Test deletion is forbidden", "Removing or weakening an existing assertion is forbidden",
                             "Removing or weakening an assertion in a new test is forbidden"}:
            return "变更尝试删除测试或削弱断言，已阻止写入。"
        return "变更未通过测试完整性检查，已阻止写入。"
    if error.code == "mapping_invalid":
        if error.message in {"New test must map to a plan step declaring adds_tests",
                             "New test must map to a step declaring adds_tests"}:
            return "新增测试未关联到声明 adds_tests=true 的已审批计划步骤，已阻止写入。"
        if error.message == "Write criteria must be approved for this file and plan step":
            return "当前写入的验收条件未获该文件和计划步骤授权。"
        return "写入的计划步骤、文件或验收条件与已审批计划不匹配，已阻止写入。"
    code = error.code
    if code == "analysis_tool_failed":
        # The tool error contains only an allowlisted code here, never raw output.
        code = error.message if error.message in {
            "repository_path", "repository_boundary", "repository_denied", "tool_timeout",
        } else code
    if code == "repository_path":
        return f"{action}尝试读取不存在、不可访问或类型不匹配的文件或目录。"
    if code in {"repository_denied", "repository_boundary"}:
        return f"{action}尝试访问受限制路径。"
    if code in {"analysis_contract", "implementation_contract", "review_contract", "llm_schema",
                "llm_protocol", "llm_tool_schema", "llm_tool_protocol", "invalid_arguments"}:
        return f"模型返回结果不符合{action}格式。"
    if code in {"evidence_stale", "stale_evidence"}:
        return "分析引用的代码证据已变化，请重新分析。"
    if code == "evidence_required":
        return "已有项目的分析未提供有效代码证据。"
    if code in {"policy_denied", "unknown_tool", "llm_tool_unknown"}:
        return f"{action}请求超出任务允许的工具或权限范围。"
    if code == "tool_timeout":
        return f"{action}工具执行超时。"
    if code == "llm_timeout":
        return "模型请求超时，请检查模型服务后重试。"
    if code == "llm_network":
        return "无法连接模型服务，请检查服务和网络配置。"
    if code == "llm_config":
        return "模型配置或凭据不可用，请检查模型设置。"
    if code == "llm_http":
        return {
            "authentication": "模型鉴权失败，请检查凭据和服务地址。",
            "permission": "模型访问被拒绝，请检查访问权限。",
            "network": "模型请求超时，请检查模型服务后重试。",
            "rate_limit": "模型服务调用受限，请稍后重试。",
            "server": "模型服务暂时不可用，请稍后重试。",
        }.get(getattr(error, "category", None), "模型服务拒绝请求，请检查模型配置。")
    return f"{action}未完成，请根据错误码检查任务详情。"


class MCPTransportError(ForgePilotError):
    """Safe HTTP recovery metadata; never retain headers, bodies or session IDs."""
    def __init__(self, code, message, *, status_code=None, retry_after_seconds=None):
        super().__init__(code, message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds


class MCPRequestError(ForgePilotError):
    """A validated JSON-RPC error ends one request, not its healthy session."""
    def __init__(self, message="MCP server rejected the request"):
        super().__init__("mcp_request", message)
