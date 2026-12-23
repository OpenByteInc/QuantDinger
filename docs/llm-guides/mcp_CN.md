# 扩展 MCP 工具

[任务索引](README_CN.md) · [English](mcp.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 为 get_price 增加模拟测试，确认交易场所和产品类型都能传到接口，先核对现有 Agent 契约。

1. 从 [MCP 服务](../../mcp_server/src/quantdinger_mcp/server.py) 跟踪 `get_price` 到 [Agent API](../agent/agent-openapi.json)。优先复用已有路由，修改公共契约前确认范围。
2. 同步 `MCP_TOOL_NAMES`、注册、[风险标注](../../mcp_server/src/quantdinger_mcp/tool_contract.py)、[工具元数据](../../backend_api_python/app/services/ai_tool_registry.py)及 [MCP 文档](../../mcp_server/README_CN.md)，按需更新翻译、示例和数量。
3. 已确认的接口修改应同步 [Agent 路由](../../backend_api_python/app/routes/agent_v1/)、权限范围和 Agent 规范。覆盖权限不足、跨租户、脱敏和写操作重试，保留幂等与人工授权。

```sh
python scripts/contribute.py mcp --check
```

检查契约对齐和 MCP 包两组测试。失败时对比 HTTP 方法、路径、权限和注册信息。提供脱敏请求与响应样例。
