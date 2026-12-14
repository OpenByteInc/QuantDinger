# Agent 与 MCP 文档

本目录说明外部 AI Agent 如何通过受控接口使用 QuantDinger。建议人工接入者从中文指南开始；自动化工具应以 OpenAPI 和英文标识符为准。

终端使用方法见 [CLI 中文指南](../../cli/README_CN.md)，包含查询、回测、策略启停与下单。

## 推荐阅读顺序

1. [Agent Gateway 快速开始](AGENT_QUICKSTART_CN.md)：创建令牌、验证身份、提交策略与回测。
2. [MCP 接入指南](MCP_SETUP_CN.md)：连接 Cursor、Claude Code、Codex 或远程 Agent。
3. [Cursor MCP 配置示例](cursor-mcp.example.json)：使用可替换地址与 Token 占位符的最小配置。
4. [Agent OpenAPI](agent-openapi.json)：查看 `/api/agent/v1` 的机器可读契约。
5. [API 约定](../architecture/API_CONVENTIONS.md)（英文）：理解响应、认证和接口分层。

完整功能清单见 [MCP 中文 README](../../mcp_server/README_CN.md)：80 个工具、Scope、计费、因子研究、策略进化、结果分页与功能边界。

## 权限模型

| Scope | 用途 | 典型操作 |
|---|---|---|
| `R` | 只读 | 行情、研究、账户与运行状态 |
| `W` | 写入配置 | 保存策略源码、创建停止状态的部署 |
| `B` | 研究与回测 | 提交或取消因子研究、策略进化、回测任务；查询结果另需 R |
| `N` | 通知 | 管理和触发信号提醒 |
| `T` | 交易与运行时 | 启动和停止策略、下单、紧急停止 |
| `C` | 管理 | 仅管理员使用 |

令牌权限不会绕过服务端实盘开关、标的白名单、名义金额上限、有效期、速率限制或审计。所有会产生副作用的 `W/B/N/T` 请求都应提供唯一的 `Idempotency-Key`。

## 平台管理与个人接入

**用户管理 → Agent 管理**是平台管理员视图。`GET /api/agent/v1/admin/tokens` 和 `GET /api/agent/v1/admin/audit` 仅接受人类管理员 JWT，展示全站用户的记录，并返回所属用户的 `user_id` 和 `username`。两者支持 `search`（用户名、精确用户 ID 或 Agent 名称）、`user_id`（精确所属用户）、`page` 和 `page_size`（最多 500）。响应保留 `data` 数组，新增 `pagination: {page, page_size, total}`。页面使用服务端分页；未传分页参数的旧版令牌列表请求仍返回完整列表，审计接口保留 `limit` 参数（默认 100）。

管理员可通过 `DELETE /admin/tokens/{token_id}` 撤销任意用户的令牌。`POST /admin/tokens` 仍只为当前管理员本人签发令牌。列表不返回完整令牌、哈希或请求/响应正文，超过有效期的有效令牌会显示为已过期。

**我的 Agent / MCP / CLI** 使用 `/me/tokens` 和 `/me/audit`，始终只显示并管理当前用户自己的记录，管理员访问个人入口时也一样。普通用户 JWT 和 Agent Token 均不能访问平台管理接口。

## 语言与契约约定

- 中文页面解释操作流程和风险；英文页面与代码中的路由、字段、Scope、环境变量保持原样。
- `agent-openapi.json` 是 Agent HTTP 接口的权威契约。
- Human Web API 另见 [Web API 文档](../api/README_CN.md)，不要混用人类 JWT 与 Agent Token。

仓库级编码 Agent 指令统一维护在根目录的 [`AGENTS.md`](../../AGENTS.md)。各工具的入口文件只负责加载这份规则，不在本目录重复维护。

两个列表均支持 `scope=R|W|B|N|C|T`，分别表示读取、工作区写入、回测、通知、凭据管理和交易。令牌还可按 `status=active|revoked|expired`、`paper_only=true|false` 筛选；审计日志可按 `method=GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS`、`result=2xx|3xx|4xx|5xx|429` 筛选，`4xx` 包含 `429`。日志关键词也支持匹配接口路径。所有筛选条件取交集后统计总数并分页；空值或不传表示全部，无效值返回 HTTP 400。不采集客户端来源分类。
