# Extend an MCP tool

[All tasks](README.md) · [简体中文](mcp_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Add a mocked test that get_price forwards the selected venue and product without dropping either field. Check the existing Agent contract first.

1. Trace `get_price` from [the MCP server](../../mcp_server/src/quantdinger_mcp/server.py) to the [Agent API](../agent/agent-openapi.json). Prefer existing routes. Agree on public contract changes before implementing them.
2. Keep `MCP_TOOL_NAMES`, registration, [risk annotations](../../mcp_server/src/quantdinger_mcp/tool_contract.py), [tool metadata](../../backend_api_python/app/services/ai_tool_registry.py), and [MCP docs](../../mcp_server/README.md) aligned. Update translated docs, examples and counts where applicable.
3. For an approved endpoint change update [Agent routes](../../backend_api_python/app/routes/agent_v1/), scopes and the Agent spec together. Cover missing scope, wrong tenant, redaction and retries for writes. Preserve idempotency and human authorization.

```sh
python scripts/contribute.py mcp --check
```

Run both contract alignment and MCP package tests. On failure compare the HTTP method, path and scope with the registered tool. Show sanitized request and response fixtures.
