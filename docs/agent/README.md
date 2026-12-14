# Agent documentation (English)

This folder holds **agent-facing** material for coding assistants (Cursor, Claude Code, Codex, CLI bots, etc.).

| Document | Purpose |
|----------|---------|
| [CLI guide](../../cli/README.md) | Install `qd` for terminal access, research jobs, strategy lifecycle and broker orders |
| [MCP_SETUP.md](MCP_SETUP.md) | Wire Cursor / Claude Code / Codex / remote agents to a QuantDinger backend via the `quantdinger-mcp` MCP server (local stdio + remote HTTP) |
| [MCP package README](../../mcp_server/README.md) | Complete 80-tool inventory, scopes, billing, factor research, strategy evolution, result pagination and capability boundaries |
| [AGENT_QUICKSTART.md](AGENT_QUICKSTART.md) | Operator + integrator walkthrough: issue a token, call the Gateway, run paper trades |
| [cursor-mcp.example.json](cursor-mcp.example.json) | Minimal Cursor MCP configuration with replaceable endpoint and token placeholders |
| [agent-openapi.json](agent-openapi.json) | Machine-readable contract for `/api/agent/v1` (OpenAPI 3.0) |
| [../architecture/API_CONVENTIONS.md](../architecture/API_CONVENTIONS.md) | Shared HTTP conventions (envelopes, auth, Public/Internal tiers) |
| [../api/openapi.yaml](../api/openapi.yaml) | Human Web API spec (flask-smorest; migration in progress) |

**Language policy:** Machine-readable schemas, route names, scopes, environment variables, and tool identifiers remain in English as the canonical contract. Human setup guides are maintained in paired editions: [中文入口](README_CN.md) and this English entry.

## Platform administration and personal access

**User Management → Agent Management** is the platform administrator view. Its human-admin-JWT endpoints, `GET /api/agent/v1/admin/tokens` and `GET /api/agent/v1/admin/audit`, list all users' records with `user_id` and `username`. Both accept `search` (username, exact user ID or Agent name), `user_id` (exact owner), `page` and `page_size` (up to 500). Responses keep the `data` array and add `pagination: {page, page_size, total}`. The UI uses server pagination; legacy token requests without pagination parameters still return the full list, and audit requests retain the `limit` alias (default 100).

Administrators may revoke any user's token via `DELETE /admin/tokens/{token_id}`. Issuing via `POST /admin/tokens` still creates a token owned by the calling administrator. Lists never expose full tokens, hashes or request/response payloads. Expired active tokens are displayed as expired.

**My Agent / MCP / CLI** uses `/me/tokens` and `/me/audit`, which remain restricted to the signed-in user's records, including for administrators. Ordinary user JWTs and Agent Tokens cannot use the platform administration endpoints.

Repository-level coding-agent instructions live in [`AGENTS.md`](../../AGENTS.md). Tool-specific entrypoints should load that file instead of duplicating repository rules under this documentation directory.

Both lists support `scope=R|W|B|N|C|T` (read, workspace write, backtest, notifications, credentials, trading). Tokens also support `status=active|revoked|expired` and `paper_only=true|false`. Audit logs support `method=GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS` and `result=2xx|3xx|4xx|5xx|429`; `4xx` includes `429`. Audit search also matches API paths. Filters combine with AND before counting and pagination; empty or omitted values mean all, and invalid values return HTTP 400. No client-source classification is collected.
