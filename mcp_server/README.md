# QuantDinger MCP Server

<!-- mcp-name: io.github.OpenByteInc/quantdinger -->

[English](README.md) · [简体中文](README_CN.md)

Connect an MCP client to your QuantDinger account to research factors, compare strategy parameters, run backtests, manage source versions and inspect trading activity. The server wraps `/api/agent/v1` and uses the same services and saved records as the web application.

MCP 0.9.0 through 0.9.2 share the same **80 tools**. Version 0.9.2 corrects the registry namespace to match the GitHub organization. New tools require the corresponding backend update. Installing an MCP package does not update the backend. The Codex plugin provides two additional local connection tools.

## Install and run

Requires Python 3.10+ and a scoped Agent Token from QuantDinger. Get the latest [PyPI release](https://pypi.org/project/quantdinger-mcp/). Install or upgrade, then configure your backend connection:

```bash
python -m pip install --upgrade "quantdinger-mcp"
export QUANTDINGER_BASE_URL=http://localhost:8888
export QUANTDINGER_AGENT_TOKEN=qd_agent_xxx
quantdinger-mcp
```

On Windows PowerShell, set environment variables with `$env:QUANTDINGER_BASE_URL = 'http://localhost:8888'` and `$env:QUANTDINGER_AGENT_TOKEN = 'qd_agent_xxx'`. Use your actual backend origin; the client adds `/api/agent/v1`. Do not append that path to the base URL.

For an isolated installation, use `pipx install 'quantdinger-mcp'`; to run without a persistent installation, use `uvx quantdinger-mcp`. Restart your MCP client after upgrading. To install this checkout instead, run `python -m pip install ./mcp_server` from the repository root; use `python -m pip install -e './mcp_server[dev]'` for development. See the [client configuration](../docs/agent/MCP_SETUP.md) and [release procedure](RELEASE.md).

The default transport is `stdio`. Set `QUANTDINGER_MCP_TRANSPORT` to `sse` or `streamable-http` for a network transport. Optional limits include `QUANTDINGER_TIMEOUT_S`, `QUANTDINGER_MCP_JOB_STREAM_MAX_EVENTS`, `QUANTDINGER_MCP_JOB_STREAM_MAX_SECONDS`, and `QUANTDINGER_MCP_JOB_POLL_MAX_SECONDS`.

Network transports bound to a non-loopback host require a separate inbound bearer token. This token authenticates MCP clients and must not be the Agent Gateway token:

```bash
export QUANTDINGER_MCP_TRANSPORT=streamable-http
export QUANTDINGER_MCP_HOST=0.0.0.0
export QUANTDINGER_MCP_PORT=7800
export QUANTDINGER_MCP_PUBLIC_URL=https://mcp.example.com
export QUANTDINGER_MCP_AUTH_TOKEN=replace-with-a-random-32-plus-character-secret
quantdinger-mcp
```

Clients must send `Authorization: Bearer <QUANTDINGER_MCP_AUTH_TOKEN>` to `/mcp` or `/sse`. Authenticated non-loopback listeners require an HTTPS `QUANTDINGER_MCP_PUBLIC_URL`. `QUANTDINGER_MCP_ALLOW_HTTP=true` is only for a trusted private proxy that terminates TLS. For an unauthenticated private ingress that already authenticates every request, `QUANTDINGER_MCP_ALLOW_INSECURE_HTTP=true` remains a separate escape hatch; never use either setting on a directly reachable public listener.

Docker builds use the official PyPI index by default. In regions where it is slow, override it without editing the image definition: `docker build --build-arg PIP_INDEX_URL=https://your-mirror.example/simple .`.

Never place an agent token in prompts, logs, screenshots, source control, or MCP configuration that will be shared. Responses redact credential fields, and clients must not attempt to recover them.

## Tool surface

The following inventory lists all 80 tool names. The connected client's `tools/list` response supplies their exact argument schemas; [Agent OpenAPI](../docs/agent/agent-openapi.json) specifies the backing HTTP routes. MCP arguments use snake_case, while nested `config`, factor definitions and HTTP payloads use the documented camelCase keys.

| Capability | Scope | Tools |
|---|---:|---|
| Server liveness | Public | `check_health` |
| Identity, allowlists and backend capabilities | R | `whoami`, `get_capabilities` |
| Markets, canonical assets and venue specifications | R | `list_markets`, `search_symbols`, `search_assets`, `get_asset_capabilities` |
| Quotes, OHLCV and stored equity fundamentals | R | `get_price`, `get_klines`, `get_fundamentals` |
| Point-in-time universes and members | R | `list_universes`, `get_universe`, `list_universe_members` |
| Factor catalog, parameters and expression validation | R | `list_factors`, `get_factor`, `validate_factor_expression` |
| Owned custom factor library | W | `save_custom_factor`, `archive_custom_factor` |
| Single/multi-factor studies and weighted combinations | B | `submit_factor_study`, `submit_factor_benchmark` |
| Factor history and saved results | R | `list_factor_runs`, `get_factor_run` |
| Read watchlist | R | `list_watchlist` |
| Edit watchlist | W | `add_watchlist`, `remove_watchlist` |
| Chart-indicator contract, validation and library | R | `get_indicator_authoring_contract`, `validate_indicator_code`, `list_indicators`, `get_indicator` |
| Save indicators and link chart configuration | W | `save_indicator`, `link_indicator_config` |
| Strategy contract and starter templates | R | `get_strategy_authoring_contract`, `list_strategy_templates` |
| Compile, save and restore strategy source | W | `compile_strategy_code`, `save_strategy_source`, `restore_strategy_source_version` |
| Source library and version history | R | `list_strategy_sources`, `get_strategy_source`, `list_strategy_source_versions` |
| Read deployments | R | `list_strategies`, `get_strategy` |
| Create stopped deployments and edit configuration | W | `create_strategy`, `update_strategy` |
| Strategy API V2 backtests and explicit parameter batches | B | `submit_backtest`, `submit_backtest_batch` |
| Backtest history and saved results | R | `list_backtest_runs`, `get_backtest_run` |
| Frozen backtest evidence and saved-run comparison | R | `get_backtest_evidence`, `compare_backtest_runs` |
| Evolution parameter discovery and budget estimate | R | `get_evolution_parameter_space`, `estimate_evolution` |
| AI/TPE/random/grid strategy evolution | B | `submit_evolution` |
| Job status, bounded waiting, streaming and result sections | R | `list_jobs`, `get_job`, `wait_for_job`, `stream_job_until_done`, `get_job_result` |
| Cancel research/backtest jobs | B | `cancel_job` |
| Runtime and stop-command acknowledgement | R | `runtime_overview`, `get_strategy_command` |
| Account summary, holdings, worker health and local orders. Check `capabilities.runtime.snapshot_views` for unrestricted coverage | R | `runtime_overview(view="system")`, `runtime_overview(view="assets", scope="paper")`, `runtime_overview(view="runtime")`, `runtime_overview(view="orders", source="quick", window="recent")` |
| Stop a running strategy | T | `stop_strategy` |
| Broker account metadata, snapshots and positions | R | `list_trading_accounts`, `get_account_snapshot`, `list_account_positions` |
| Manual holdings or consolidated real assets in USD. Check pending, stale and incomplete flags | R | `list_portfolio_positions()`, `list_portfolio_positions(overview=True)` |
| Strategy positions, fills, pending orders and agent quick trades | R | `list_strategy_positions`, `list_strategy_trades`, `list_strategy_pending_orders`, `list_agent_quick_trades` |
| Manual portfolio and agent paper orders | R | `list_portfolio_positions`, `list_paper_orders` |
| Indicator notification tasks and immediate evaluation | N | `list_signal_alerts`, `create_signal_alert`, `update_signal_alert`, `set_signal_alert_status`, `delete_signal_alert`, `run_signal_alert` |
| Confirmed quick orders with identity verification | R+T | `place_quick_order` |
| Emergency cancellation and T-token revocation | T | `emergency_stop_trading` |
| Enabled AI model rates and owned usage statements | R | `list_ai_models`, `list_ai_usage` |

With a matching Agent Gateway, use `runtime_overview(view="assets", scope="paper", market="HKStock", symbol="00700.HK")` for one holding. Filtering runs before pagination. Results omit portfolio totals and unrelated accounts. Check incomplete and stale flags before interpreting an empty result.

## Permissions and billing

Scopes are not cumulative: for example, use R+B for discovery, submission and reading research results; add W to save custom factors or strategy sources. N also covers reading notification tasks. C is administrator-only and has no tool in this package. Token expiry, owner status, market/instrument allowlists, paper-only restrictions and server controls still apply.

Quick orders require R+T because MCP first verifies the token's paper-only status. Failed or malformed identity responses stop the operation before order submission, even when confirmation flags are supplied.

| Operation | QuantDinger credits |
|---|---|
| Factor studies and non-AI evolution (TPE/random/grid) | No research/evolution credit charge |
| AI-guided evolution | Actual model usage; requires `allow_ai_billing=true` |
| Ordinary strategy backtest | Separate configurable backtest price from `get_capabilities` |
| Evolution estimate, saved result reads, model/usage queries | Do not execute research or invoke AI |

Check `get_capabilities` for billing enablement and backtest price, `list_ai_models` for model rates and `list_ai_usage` for settled usage. The MCP client/model provider can charge separately. An evolution trial budget limits candidate evaluations, not AI tokens or a guaranteed monetary amount.

Every mutating W/B/N/T tool requires a caller-generated `idempotency_key`; retries of the same request must reuse it. `stop_strategy` requires `confirm_stop=true`. `place_quick_order` requires `confirm_order=true`; a live-capable token also requires `confirm_live_trading=true`. Optional `tp_price`, `sl_price`, `trailing_stop_pct`, and `trailing_activation_pct` are forwarded to the shared Quick Trade execution path. Trailing fields are decimal ratios (`0.02` = 2%). Unsupported venue/market combinations and protection on paper orders are rejected before entry. `pending_fill` means protection is not active yet; `failed` requires checking exchange orders before any further action, not repeating the entry. Server-side trading flags, allowlists, and per-order/per-day notional caps still apply.

## Research workflows

Use `get_capabilities` first. The 0.9 series exposes 80 tools and requires the matching Agent Gateway update for the new routes. The removed `cancel_open_paper_orders` alias previously invoked the tenant-wide emergency stop; use `emergency_stop_trading` only when that full action is intended.

### Factor laboratory

1. Select visible inputs with `list_universes`, `list_universe_members`, `list_factors` and `get_factor`. Validate a custom expression before saving it.
2. Call `submit_factor_study` with a universe, dates and 1–40 unique factor definitions. Each definition contains `factorId` and optional `factorParams`, `direction` (+1/-1), and `weight`.
3. One factor runs an individual study. Multiple factors compare on shared data; `combine=true` additionally evaluates their weighted combination. Full-period research is the default. Segmented evaluation is available for multiple factors only.
4. Wait for the returned job, then inspect IC, grouped returns, turnover, costs and data provenance through the result sections. Saved records are also visible in the web laboratory.

`submit_factor_benchmark` is the separate multi-factor segmented benchmark entry with train-fraction and statistical-threshold arguments. It does not have the full-period default of `submit_factor_study`. Factor research does not generate executable strategies, stops, take profits or position-management rules.

### Strategy evolution

For strategy evolution, discover declared parameters, call `estimate_evolution`, then submit the selected budget and returned `source_hash`. Full-period comparison is the default; segmented validation is optional. AI guidance requires `allow_ai_billing=true` and charges actual model usage. Random, grid and TPE evolution do not invoke AI or charge AI credits. Ordinary strategy backtests follow the separate backtest price reported by `get_capabilities`.

The estimate returns `sourceHash`; pass that value as the MCP `source_hash` argument. The backend checks source ownership and rejects a changed source. Copy declared parameter names, types and bounds from `get_evolution_parameter_space`; up to 8 parameters can be searched together. Search does not require evaluating every possible combination.

| `config.method` | Candidate budget (`config.trials`) | Behavior |
|---|---:|---|
| `ai` | 16–500 | AI proposes parameter groups, then adapts from measured results alongside adaptive search |
| `tpe` (default) | 24–500 | Adaptive search based on measured scores; no AI call |
| `random` | 1–500 | Random sampling within the parameter domains |
| `grid` | 1–5,000 | Grid coverage bounded by the requested budget |

The default budget is 64; the actual number of unique candidates can be smaller than the budget. Objectives are `return`, `drawdown` and `balanced`, and apply to every method. `config.evaluationMode` is `full` by default or `segmented` when requested. The estimate reports candidate and backtest counts; baseline/diagnostic runs can make the backtest count larger. Estimates do not run backtests or AI. Results do not automatically overwrite source parameters or start a strategy.

### Jobs and saved results

Read large results through `get_job_result`, `get_factor_run` or `get_backtest_run`: start with `section="summary"`, read the returned `sections`, then request the relevant section. List sections support `limit` (default 50, maximum 200), `offset` and `next_offset`; object sections are returned as objects. History lists default to 20 records, with a maximum of 100 per page. The original `get_job` response remains available for complete job reads.

`job_id` identifies asynchronous execution; `runId` identifies a saved backtest/factor record. They are not interchangeable. For multi-factor research, read the job result for the comparison/combination and its child factor-run IDs. Evolution evidence is read through jobs. A waiting/streaming timeout ends that read, not the job; resume using its existing ID instead of resubmitting. Cancellation requires `confirm_cancel=true` and a new idempotency key.

## External-AI parameter research

The user's own AI can propose parameters without invoking a platform model:

1. Call `submit_backtest_batch` with owned `source_id` (optional `version_id`) or `code`, shared dates/capital/costs, and 1–20 `candidates`. Each candidate is a parameter object overriding common `params`. The first candidate is the comparison baseline; include the original parameters there when needed. No extra baseline run is added. Duplicate effective combinations are rejected.
2. Candidates execute sequentially using batch-local market data, fundamentals, universe membership and rule caches. Each successful candidate saves its own backtest record. Poll the job and read `get_job_result(section="ranking")` for candidate indices, run IDs, metrics, deltas and ranks. `sort_by` supports `return`, `sharpe` and `drawdown` (lowest absolute drawdown first). No strategy is saved or deployed automatically.
3. Read `get_backtest_evidence(run_id=..., include_source=true)` for frozen source, parameters, manifest, cost settings, actual data ranges/hashes, execution assumptions and storage limits. New backtests save full source snapshots; old records without one report `source.status="unavailable"`. Mutable editor code is never substituted.
4. Filter `list_backtest_runs` by `source_id`, `strategy_id`, `symbol`, `market`, `timeframe` and dates. `start_date`/`end_date` select overlapping backtest intervals; `created_from`/`created_to` select inclusive UTC creation dates. Pagination applies after filtering. Symbol filters also inspect static basket members and compact saved data coverage, so multi-instrument runs can be found by a constituent; older dynamic records without saved coverage cannot be matched that way.
5. Use `compare_backtest_runs(run_ids=[...], baseline_id=...)` for 2–20 owned records. It returns metric deltas and differing settings/data identities. Unknown evidence remains unknown; differing conditions are not certified comparable. Return, drawdown and win-rate deltas use percentage points. Reads do not invoke AI or charge credits.

Batch billing uses the ordinary backtest price once per candidate. All deductions and job creation share one transaction; insufficient balance queues no batch and retains no deductions. Reuse the same idempotency key for identical retries. Failed/cancelled batches refund unfinished candidates; completed candidates retain their ordinary charge and saved history. The billing receipt links completed candidates to their `runId`, also available in progress `runIds`. One batch occupies one existing job slot, without concurrent child jobs.

```text
submit_backtest_batch(
  source_id=12, start_date="2025-01-01", end_date="2025-12-31",
  commission=0.0005, slippage=0.0005,
  candidates=[{"lookback": 20}, {"lookback": 40}, {"lookback": 60}],
  sort_by="return", idempotency_key="source-12-parameter-study-1"
)
```

## Strategy API V2 workflow

Executable strategy code must define `initialize(context)` and declare its universe and subscriptions. It must provide `handle_data`, `on_rebalance`, or a scheduled callback. The manifest owns instruments, markets, frequencies, factor dependencies, warmup, and leverage policy.

Compile and save a source before creating a stopped deployment:

```text
compile_strategy_code(code="...Strategy API V2 Python...", idempotency_key="compile-btc-momentum-v1")
save_strategy_source(name="btc-momentum", code="...Strategy API V2 Python...", idempotency_key="save-btc-momentum-v1")
```

Use the returned source id:

```text
create_strategy(
  name="btc-momentum",
  source_id=12,
  initial_capital=10000,
  execution_mode="signal",
  params={"lookback": 40},
  idempotency_key="deploy-btc-momentum-v1"
)
```

Run a backtest directly from V2 code:

```text
submit_backtest(
  code="...Strategy API V2 Python...",
  start_date="2025-01-01",
  end_date="2025-12-31",
  initial_capital=10000,
  params={"lookback": 40},
  idempotency_key="btc-momentum-2025"
)
```

Market, symbol, and timeframe are not backtest parameters. They come from the compiled strategy manifest. Use `wait_for_job` or `stream_job_until_done` to obtain the result.

Alternatively, supply `source_id` and an optional owned `version_id` instead of code. The submitted job freezes that source version. Creating a deployment leaves it stopped; MCP does not expose strategy startup. Start it from the strategy UI or the [QuantDinger CLI](../cli/README.md). A stop response with `status=stopping` is an accepted command, not a completed stop; poll `get_strategy_command` with its `command_id` for worker acknowledgement.

Indicators are chart-only. Validate and save them through the indicator tools, then convert the idea into Strategy API V2 code before using `submit_backtest` or `create_strategy`.

Restoring a source snapshot requires `confirm_restore=true`. The emergency stop requires confirmation, attempts to cancel agent-originated live orders, cancels paper orders, revokes every active tenant T token, and reports exchange cancellations needing human follow-up.

## Capability boundaries

- `get_fundamentals` reads stored US/HK/CN equity snapshots, optionally as of a date, with availability, source and freshness information. It does not synchronize financial statements or create missing data.
- Quote/K-line requests can specify `exchange_id` and `market_type`. Availability follows the connected backend, provider and token allowlists; MCP does not add a historical K-line warehouse or synchronization task.
- Strategy startup, broker-credential provisioning, automatic factor-to-strategy generation and standalone AI report generation are not exposed. Creating a deployment leaves it stopped. Updating configuration is not authorization to start trading.
- `stop_strategy` stops execution without requesting position liquidation. The tenant-wide emergency stop is a different action; it is not an ordinary paper-order cancellation tool.

The optional Docker network service is enabled explicitly:

```bash
QUANTDINGER_AGENT_TOKEN=qd_agent_xxx \
QUANTDINGER_MCP_AUTH_TOKEN="$(openssl rand -hex 32)" \
docker compose --profile mcp up -d --build mcp
```

## Development

```bash
pip install -e './mcp_server[dev]'
pytest mcp_server/tests
```

## Connection checks

After changing the package, restart the MCP client process. Check `check_health`, then `whoami`, then `get_capabilities`. Health alone does not verify token permissions or support for new research routes.

| Symptom | Check |
|---|---|
| Missing new tools | Installed package version and client process/cache; compare `tools/list` with the inventory above |
| New tool returns 404 | Backend origin/path and backend version; upgrading only MCP does not add HTTP routes |
| 401 / 403 | Active owner/token, expiry, scopes, allowlists and server controls |
| 409 on retry | Reuse a key only with the identical request; refresh the source hash if strategy code changed |
| Job wait times out | Read the same job again; do not create a duplicate submission |
| Empty fundamentals or limited history | Inspect returned availability and actual data dates; the tool does not fill missing provider data |
