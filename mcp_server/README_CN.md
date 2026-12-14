# QuantDinger MCP Server

[English](README.md) · [简体中文](README_CN.md)

通过 MCP 客户端连接自己的 QuantDinger 账户，研究因子、比较策略参数、运行回测、管理源码版本和查看交易状态。MCP 封装 `/api/agent/v1`，与网页使用同一套服务和研究记录。

本文对应 **MCP 0.9.0，共 80 个工具**。新增工具需要后端部署对应版本；只升级 MCP 包不会更新后端接口。Codex 插件另外提供两个本地连接工具，不计入这个独立 MCP 包。

## 安装与运行

需要 Python 3.10+ 和 QuantDinger Agent Token。[0.9.0 已发布到 PyPI](https://pypi.org/project/quantdinger-mcp/0.9.0/)。安装或升级后，配置后端连接：

```bash
python -m pip install --upgrade "quantdinger-mcp==0.9.0"
export QUANTDINGER_BASE_URL=http://localhost:8888
export QUANTDINGER_AGENT_TOKEN=qd_agent_xxx
quantdinger-mcp
```

Windows PowerShell 使用 `$env:QUANTDINGER_BASE_URL = 'http://localhost:8888'` 和 `$env:QUANTDINGER_AGENT_TOKEN = 'qd_agent_xxx'` 设置变量。地址应填写实际后端地址，不要附加 `/api/agent/v1`，客户端会自动补齐。

需要独立安装环境时，可使用 `pipx install 'quantdinger-mcp==0.9.0'`；直接运行可使用 `uvx quantdinger-mcp==0.9.0`。升级后重启 MCP 客户端。安装当前仓库源码时，从仓库根目录运行 `python -m pip install ./mcp_server`；开发时使用 `python -m pip install -e './mcp_server[dev]'`。另见[客户端配置](../docs/agent/MCP_SETUP_CN.md)与[发布流程](RELEASE.md)。

默认传输方式为 `stdio`。网络传输支持 `sse`、`streamable-http`。可配置 `QUANTDINGER_TIMEOUT_S`、`QUANTDINGER_MCP_JOB_STREAM_MAX_EVENTS`、`QUANTDINGER_MCP_JOB_STREAM_MAX_SECONDS`、`QUANTDINGER_MCP_JOB_POLL_MAX_SECONDS` 限制请求或等待时间。

监听非回环地址时，需要独立的入口令牌，不能复用 Agent Token：

```bash
export QUANTDINGER_MCP_TRANSPORT=streamable-http
export QUANTDINGER_MCP_HOST=0.0.0.0
export QUANTDINGER_MCP_PORT=7800
export QUANTDINGER_MCP_PUBLIC_URL=https://mcp.example.com
export QUANTDINGER_MCP_AUTH_TOKEN=replace-with-a-random-32-plus-character-secret
quantdinger-mcp
```

客户端访问 `/mcp` 或 `/sse` 时携带 `Authorization: Bearer <QUANTDINGER_MCP_AUTH_TOKEN>`。非回环鉴权监听需要 HTTPS 的 `QUANTDINGER_MCP_PUBLIC_URL`。`QUANTDINGER_MCP_ALLOW_HTTP=true` 仅适用于可信内网中负责 TLS 的反向代理；`QUANTDINGER_MCP_ALLOW_INSECURE_HTTP=true` 是另一项独立配置，仅适用于已经对每次请求鉴权的私有入口，不能直接暴露到公网。

Docker 构建默认使用官方 PyPI。需要镜像源时，在 `mcp_server` 目录使用 `docker build --build-arg PIP_INDEX_URL=https://your-mirror.example/simple .`，无需修改 Dockerfile。

真实令牌不要放入提示词、日志、截图、版本库或共享配置。工具响应会脱敏，不应尝试还原凭据。

## 支持的功能与工具

下面列出全部 80 个工具。精确参数以 MCP 客户端的 `tools/list` 为准；对应 HTTP 接口见 [Agent OpenAPI](../docs/agent/agent-openapi.json)。MCP 顶层参数使用 snake_case；嵌套 `config`、因子定义和 HTTP 请求体按各自契约使用 camelCase。

| 功能 | Scope | 工具 |
|---|---:|---|
| 服务存活检查 | Public | `check_health` |
| 身份、白名单与后端能力 | R | `whoami`, `get_capabilities` |
| 市场、统一资产搜索与交易规格 | R | `list_markets`, `search_symbols`, `search_assets`, `get_asset_capabilities` |
| 报价、K 线和已存储的股票基本面 | R | `get_price`, `get_klines`, `get_fundamentals` |
| 时点标的池与成分 | R | `list_universes`, `get_universe`, `list_universe_members` |
| 因子目录、参数与表达式校验 | R | `list_factors`, `get_factor`, `validate_factor_expression` |
| 自定义因子保存与归档 | W | `save_custom_factor`, `archive_custom_factor` |
| 单因子、多因子与加权组合研究 | B | `submit_factor_study`, `submit_factor_benchmark` |
| 因子研究历史与结果 | R | `list_factor_runs`, `get_factor_run` |
| 查看自选列表 | R | `list_watchlist` |
| 编辑自选列表 | W | `add_watchlist`, `remove_watchlist` |
| 图表指标契约、校验与指标库 | R | `get_indicator_authoring_contract`, `validate_indicator_code`, `list_indicators`, `get_indicator` |
| 保存指标与关联图表配置 | W | `save_indicator`, `link_indicator_config` |
| 策略开发契约与模板 | R | `get_strategy_authoring_contract`, `list_strategy_templates` |
| 编译、保存和恢复策略源码 | W | `compile_strategy_code`, `save_strategy_source`, `restore_strategy_source_version` |
| 源码库与版本历史 | R | `list_strategy_sources`, `get_strategy_source`, `list_strategy_source_versions` |
| 查看策略部署 | R | `list_strategies`, `get_strategy` |
| 创建停止状态的部署、修改配置 | W | `create_strategy`, `update_strategy` |
| Strategy API V2 策略回测与指定参数批量回测 | B | `submit_backtest`, `submit_backtest_batch` |
| 回测历史与保存结果 | R | `list_backtest_runs`, `get_backtest_run` |
| 冻结回测依据与历史记录对比 | R | `get_backtest_evidence`, `compare_backtest_runs` |
| 发现进化参数与估算预算 | R | `get_evolution_parameter_space`, `estimate_evolution` |
| AI/TPE/随机/网格策略进化 | B | `submit_evolution` |
| 任务状态、限时等待、事件流与结果分段读取 | R | `list_jobs`, `get_job`, `wait_for_job`, `stream_job_until_done`, `get_job_result` |
| 取消研究或回测任务 | B | `cancel_job` |
| 运行状态与停止命令执行回执 | R | `runtime_overview`, `get_strategy_command` |
| 系统概览、实盘与模拟持仓、运行健康状态、本地订单。须具备全市场及全标的读取权限，可查 `capabilities.runtime.snapshot_views` | R | `runtime_overview(view="system")`、`runtime_overview(view="assets", scope="paper")`、`runtime_overview(view="runtime")`、`runtime_overview(view="orders", source="quick", window="recent")` |
| 停止运行中的策略 | T | `stop_strategy` |
| 交易账户元数据、快照与持仓 | R | `list_trading_accounts`, `get_account_snapshot`, `list_account_positions` |
| 手动持仓及真实资产总览（美元），检查 pending、stale 和 incomplete | R | `list_portfolio_positions()`, `list_portfolio_positions(overview=True)` |
| 策略持仓、成交、挂单与 Agent 闪电交易记录 | R | `list_strategy_positions`, `list_strategy_trades`, `list_strategy_pending_orders`, `list_agent_quick_trades` |
| 手工投资组合与 Agent 模拟订单 | R | `list_portfolio_positions`, `list_paper_orders` |
| 指标信号通知任务与立即检查 | N | `list_signal_alerts`, `create_signal_alert`, `update_signal_alert`, `set_signal_alert_status`, `delete_signal_alert`, `run_signal_alert` |
| 身份校验后经确认的闪电下单 | R+T | `place_quick_order` |
| 紧急撤单并撤销 T Token | T | `emergency_stop_trading` |
| 可用 AI 模型价格与个人用量账单 | R | `list_ai_models`, `list_ai_usage` |

后端更新后，可用 `runtime_overview(view="assets", scope="paper", market="HKStock", symbol="00700.HK")` 查询单个标的。系统先筛选再分页，仅返回匹配的持仓和相关账户，不包含组合总额。遇到空结果时，先检查数据是否完整、是否过期。

## 权限与费用

Scope 不会自动包含其他 Scope。例如完成研究输入查询、提交和读取结果通常需要 R+B；保存因子或策略源码还需要 W。通知任务的读取也需要 N。C 为管理员权限，本 MCP 包没有对应工具。令牌有效期、所属账户状态、市场/标的白名单、模拟盘限制和服务端开关仍然生效。

闪电下单需要 R+T，因为 MCP 会先查询令牌是否仅支持模拟盘。身份查询失败或响应缺少有效状态时，会在提交订单前停止，即使传入确认参数也不会跳过检查。

| 操作 | QuantDinger 积分 |
|---|---|
| 因子研究、非 AI 策略进化（TPE/随机/网格） | 不收取研究/进化积分 |
| AI 引导进化 | 按实际模型用量计费，需要 `allow_ai_billing=true` |
| 普通策略回测 | 按 `get_capabilities` 返回的独立回测价格计费 |
| 进化预算估算、历史结果读取、模型价格和用量查询 | 不执行研究、不调用 AI |

使用 `get_capabilities` 查看计费开关与回测单价，`list_ai_models` 查看模型价格，`list_ai_usage` 查看已结算用量。MCP 客户端自身使用的模型可能另行收费。候选预算限制参数试验数量，不是 AI Token 上限或固定费用承诺。

所有有副作用的 W/B/N/T 工具都需要调用方生成 `idempotency_key`，同一请求重试必须复用原键；修改请求后使用新键。恢复源码版本、归档因子、取消任务、删除或立即触发通知、停止策略、下单和紧急停止还需要各工具对应的明确确认参数。`compile_strategy_code` 也属于需要 W 和幂等键的接口。

## 因子研究实验室

1. 使用 `list_universes`、`list_universe_members`、`list_factors`、`get_factor` 选择可见标的池与因子。自定义表达式先校验，再保存。
2. 调用 `submit_factor_study`，提供标的池、日期和 1–40 个不同因子。每项包含 `factorId`，可附带 `factorParams`、`direction`（+1/-1）及 `weight`。
3. 一个因子进行独立研究；多个因子使用相同数据比较；设置 `combine=true` 额外研究加权组合。默认使用完整区间；多因子研究还可选择分段验证，单因子不支持分段或组合。
4. 等待任务后，从结果分段读取 IC、分层收益、换手、费用和数据来源。保存记录也能在网页因子实验室中查看。

`submit_factor_benchmark` 是独立的多因子分段基准入口，提供训练比例和统计阈值参数；它与 `submit_factor_study` 的完整区间默认行为不同。因子研究不生成可执行策略，也不生成止盈止损或仓位管理规则。

## 策略进化

先用 `get_evolution_parameter_space` 读取已保存策略声明的参数，再用 `estimate_evolution` 估算预算，最后调用 `submit_evolution`。将估算响应的 `sourceHash` 传入 MCP 参数 `source_hash`，后端会校验源码所属用户和源码是否发生变化。

最多同时搜索 8 个参数，参数名称、类型和边界沿用发现接口的返回值。不需要穷举整个参数空间。

| `config.method` | 候选预算 `config.trials` | 行为 |
|---|---:|---|
| `ai` | 16–500 | AI 提出参数组合，再根据实际测量结果调整方向，并配合自适应搜索 |
| `tpe`（默认） | 24–500 | 根据已有试验分数自适应搜索，不调用 AI |
| `random` | 1–500 | 在参数范围内随机抽样 |
| `grid` | 1–5,000 | 在预算内覆盖参数网格 |

默认预算 64；实际不同候选数量可能少于预算。优化目标 `return`、`drawdown`、`balanced` 对所有搜索方法生效。`config.evaluationMode` 默认为 `full`，需要时选择 `segmented`。估算会返回候选数与回测数；原策略对照、诊断等额外运行会使回测数超过候选数。估算本身不运行回测、不调用 AI。

AI 引导需要授权 `allow_ai_billing=true`，按实际用量计费。其他方法不收取 AI/进化积分。进化结果不会自动覆盖源码参数或启动交易。

## 异步任务与结果读取

`job_id` 是异步任务编号，`runId` 是保存的回测或因子研究记录编号，二者不能混用。

- 任务提交后，用 `wait_for_job` 或 `stream_job_until_done` 等待。等待超时不会取消任务；继续查询原任务即可，不要重复提交。
- 用 `get_job_result`、`get_factor_run`、`get_backtest_run` 的 `section="summary"` 获取摘要和 `sections`，再按返回名称读取所需分段。
- 列表分段默认每页 50 条，最多 200 条，使用 `offset` 和 `next_offset` 翻页；对象分段直接返回对象。历史列表默认每页 20 条、最多 100 条。`get_job` 仍可读取完整任务。
- 多因子的比较、组合与子因子记录编号从任务结果读取；策略进化结果通过任务读取。
- 取消任务需要 B、`confirm_cancel=true` 和新的幂等键。

## 外部 AI 参数研究

用户自己的 AI 提出参数方案，由 MCP 执行回测，不调用平台模型：

1. `submit_backtest_batch` 接收 `source_id`（可选 `version_id`）或 `code`、统一的日期/资金/费用，以及 1–20 个 `candidates` 参数对象。每组覆盖公共 `params`；第一组作为比较基准，需要与原策略比较时把原参数放在第一组。不会额外自动跑一次基准，重复的有效参数组合会被拒绝。
2. 一个任务顺序执行候选，批内复用行情、基本面、股票池成员和交易规则缓存。每个成功候选保存独立回测记录。通过任务 ID 读取 `get_job_result(section="ranking")` 获取候选序号、记录 ID、指标、差值和排名。`sort_by` 支持 `return`、`sharpe`、`drawdown`，回撤按绝对值从小到大排列。不会自动保存或启动策略。
3. `get_backtest_evidence(run_id=..., include_source=true)` 读取当次冻结的源码、参数、合约清单、费用、实际数据范围与哈希、执行假设和存储精度。新回测保存完整源码；旧记录没有快照时返回 `source.status="unavailable"`，不会用编辑器当前代码冒充历史源码。
4. `list_backtest_runs` 支持 `source_id`、`strategy_id`、`symbol`、`market`、`timeframe` 和日期筛选。`start_date`/`end_date` 筛选回测区间有重叠的记录，`created_from`/`created_to` 筛选 UTC 创建日期（含首尾日期），筛选后再分页。标的筛选也匹配静态组合成员和已保存的精简行情覆盖信息；缺少覆盖信息的旧动态股票池记录无法按成员查找。
5. `compare_backtest_runs(run_ids=[...], baseline_id=...)` 对比 2–20 条本人记录，返回排名、指标差值以及设置和数据一致性。缺少依据时标记未知，不把不同条件认证为同口径。收益、回撤和胜率差值使用百分点。读取操作不调用 AI、不扣积分。

批量任务按普通回测价格逐组计费。整批扣费和任务创建在同一事务中；余额不足不会提交任务或保留扣款。同一个幂等键重试相同请求不会重复扣费。中途失败或取消只退还未完成候选的费用；已完成候选正常计费并保留历史，计费回执会关联其 `runId`，也可从进度中的 `runIds` 找到。一批占用一个现有任务槽位，不同时启动多个子任务。

```text
submit_backtest_batch(
  source_id=12, start_date="2025-01-01", end_date="2025-12-31",
  commission=0.0005, slippage=0.0005,
  candidates=[{"lookback": 20}, {"lookback": 40}, {"lookback": 60}],
  sort_by="return", idempotency_key="source-12-parameter-study-1"
)
```

## 策略开发、回测与运行

可执行策略使用 Strategy API V2：定义 `initialize(context)`，声明标的池和行情订阅，并实现 `handle_data`、`on_rebalance` 或调度回调。市场、标的、周期、依赖、预热和杠杆策略由编译后的 manifest 决定。

先获取开发契约或模板，编译、保存源码，再按需求回测或创建停止状态的部署：

```text
compile_strategy_code(code="...Strategy API V2 Python...", idempotency_key="compile-v1")
save_strategy_source(name="trend", code="...Strategy API V2 Python...", idempotency_key="save-v1")
submit_backtest(
  source_id=12,
  start_date="2025-01-01",
  end_date="2025-12-31",
  initial_capital=10000,
  params={"lookback": 40},
  idempotency_key="backtest-2025"
)
```

示例源码和 `source_id` 需替换为实际内容或保存响应中的编号。回测可以传入代码，也可传入已有 `source_id` 和可选的自有 `version_id`；提交时会固定所用源码。不能另传市场、标的或周期覆盖 manifest。

`create_strategy` 从源码创建停止状态的部署；MCP 没有启动策略工具，可通过网页或 [QuantDinger CLI](../cli/README_CN.md) 启动。`stop_strategy` 需要 T 和 `confirm_stop=true`，且不会请求平仓。响应为 `status=stopping` 表示已接受停止命令，需继续用 `get_strategy_command` 和返回的 `command_id` 查询执行器确认。

图表指标仅用于图表，不能直接传给策略回测。源码恢复需要 `confirm_restore=true`。

闪电下单需要 R+T、幂等键和 `confirm_order=true`；具备实盘能力的 Token 还需要 `confirm_live_trading=true`。服务端实盘开关、白名单和单笔/每日名义金额上限继续生效。可附带 `tp_price`、`sl_price`、`trailing_stop_pct`、`trailing_activation_pct`，后两项使用小数比例（`0.02` 表示 2%）；不支持的市场/交易所组合、模拟订单保护参数会在入场前拒绝。`pending_fill` 表示保护尚未生效；`failed` 时先检查交易所订单，避免重复入场。

`emergency_stop_trading` 需要明确确认，会尝试取消 Agent 实盘订单、取消模拟订单并撤销该租户所有有效 T Token；响应会列出需要继续处理的交易所取消失败项。原来的 `cancel_open_paper_orders` 实际调用了这个完整紧急停止流程，已删除该误导性别名。

## 功能边界

- `get_fundamentals` 读取已存储的美股、港股、A 股基本面快照，可指定 `as_of`；响应包含可用性、来源和新鲜度。不负责同步财报或补齐缺失数据。
- 报价与 K 线可指定 `exchange_id` 和 `market_type`。可用数据由后端、数据源和令牌白名单决定；MCP 不增加历史 K 线仓库或同步任务。
- 不提供策略启动、交易账户凭据配置、因子自动生成策略、独立 AI 投研报告生成工具。创建或修改部署配置不代表授权启动交易。
- 紧急停止与普通策略停止职责不同，不能当作普通模拟订单撤单使用。

## Docker 与开发验证

从后端仓库根目录显式启用可选 MCP 服务：

```bash
QUANTDINGER_AGENT_TOKEN=qd_agent_xxx \
QUANTDINGER_MCP_AUTH_TOKEN="$(openssl rand -hex 32)" \
docker compose --profile mcp up -d --build mcp
```

开发测试：

```bash
python -m pip install -e './mcp_server[dev]'
pytest mcp_server/tests
```

## 连接检查与排错

更新包后重启 MCP 客户端进程，依次调用 `check_health`、`whoami`、`get_capabilities`。仅通过存活检查不能证明令牌权限正确或新增接口已经部署。

| 现象 | 检查项 |
|---|---|
| 缺少新增工具 | 安装版本、客户端进程/缓存，并将 `tools/list` 与上方清单对照 |
| 新工具返回 404 | 后端地址、路径与部署版本；只升级 MCP 不会增加后端接口 |
| 401 / 403 | 账户与 Token 状态、有效期、Scope、白名单和服务端开关 |
| 重试返回 409 | 幂等键只能用于完全相同的请求；源码修改后重新取得 hash |
| 等待任务超时 | 继续读取原任务，不要创建重复任务 |
| 基本面为空或历史不足 | 查看可用性与实际数据日期；工具不会补齐数据源缺失内容 |
