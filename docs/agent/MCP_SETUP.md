# MCP Setup

QuantDinger's MCP server wraps the Agent Gateway and keeps the REST API as the source of truth.

## Install

MCP **0.9.0 with 80 tools** is [available on PyPI](https://pypi.org/project/quantdinger-mcp/0.9.0/). Install or upgrade:

```bash
python -m pip install --upgrade "quantdinger-mcp==0.9.0"
```

Alternatively, use `pipx install 'quantdinger-mcp==0.9.0'` for an isolated installation or `uvx quantdinger-mcp==0.9.0` to run directly. To install this checkout, run `python -m pip install ./mcp_server` from the repository root; for development, use `python -m pip install -e './mcp_server[dev]'`. New tools also require the corresponding backend and worker update.

For the new read-only views, deploy the matching Agent Gateway first. Use `runtime_overview(view="assets", scope="paper", symbol="00700.HK", market="HKStock")` to look up one holding. An older gateway may return a 501 compatibility error through MCP. Calls without arguments remain compatible.

Set these environment variables in the MCP client process:

```text
QUANTDINGER_BASE_URL=http://localhost:8888
QUANTDINGER_AGENT_TOKEN=qd_agent_xxx
```

Run `quantdinger-mcp` for the default `stdio` transport. For network use, set `QUANTDINGER_MCP_TRANSPORT=sse` or `streamable-http`, plus optional `QUANTDINGER_MCP_HOST` and `QUANTDINGER_MCP_PORT`.

Use the actual backend origin for `QUANTDINGER_BASE_URL`, without `/api/agent/v1`. In PowerShell, use `$env:NAME = 'value'` to set each variable.

Non-loopback network listeners are denied by default unless `QUANTDINGER_MCP_AUTH_TOKEN` is set to a distinct secret of at least 32 characters. Configure `QUANTDINGER_MCP_PUBLIC_URL` to the externally reachable HTTPS base URL and send the inbound token as a Bearer token from the MCP client. The inbound token protects the MCP listener; `QUANTDINGER_AGENT_TOKEN` remains the separate upstream tenant credential.

## Client configuration

A typical stdio client entry is:

```json
{
  "mcpServers": {
    "quantdinger": {
      "command": "quantdinger-mcp",
      "env": {
        "QUANTDINGER_BASE_URL": "http://localhost:8888",
        "QUANTDINGER_AGENT_TOKEN": "qd_agent_xxx"
      }
    }
  }
}
```

Keep the configuration private. Prefer an environment-secret facility when the client supports one.

If the executable is not on the client's PATH, set `command` to its absolute path in the installed Python environment. Restart the MCP client after upgrading; check `check_health`, `whoami` and `get_capabilities` to verify the server, token and workflow support separately.

## Expected workflow

- Use market tools for discovery and OHLCV reads.
- Use universe, factor, and watchlist tools for research workspace inputs.
- Run unified single-factor, multi-factor or weighted-combination studies with `submit_factor_study`; manage owned custom factors through the expression/library tools.
- Discover strategy parameters, estimate a budget, then submit AI/TPE/random/grid evolution. Full-period comparison is the default; segmented validation is optional.
- Read saved factor/backtest history and large result sections in pages.
- Submit 1–20 explicit parameter sets with `submit_backtest_batch` under shared dates and costs; ordinary backtest pricing applies per candidate.
- Read frozen source, parameters, data coverage and execution settings with `get_backtest_evidence`; filter saved history and compare owned runs with `compare_backtest_runs` without starting new backtests.
- Check model prices and actual usage before/after AI-guided evolution. Factor studies and non-AI evolution do not consume research/evolution credits; ordinary backtests have a separate configurable price.
- Use indicator tools only for chart artifacts.
- Compile Strategy API V2 code before saving it.
- Save private Strategy API V2 sources and inspect version history.
- Create stopped deployments from saved V2 source IDs.
- Use bounded job polling or SSE streaming for backtest results.
- Use broker and execution observation tools only for reads; credential secrets are never exposed.
- Use N-scope signal-alert tools for notification automation.
- Supply a unique `idempotency_key` to every mutating W/B/N/T tool.
- Require explicit confirmation before restoring source versions, cancelling jobs, deleting alerts, delivering notifications, stopping runtime state, emergency-stopping trading, or placing any order.

The strategy manifest owns market, instrument, frequency, warmup, dependency, and leverage scope. Do not pass those as alternate backtest fields.

See the [complete tool inventory and workflows](../../mcp_server/README.md). Exact MCP argument schemas come from `tools/list`; HTTP fields and scopes are defined in [Agent OpenAPI](agent-openapi.json). Strategy startup, factor-to-strategy generation and financial/K-line synchronization are not exposed as MCP tools.
