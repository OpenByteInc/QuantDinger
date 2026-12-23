# Agent Gateway 快速开始

QuantDinger 在 `/api/agent/v1` 提供租户隔离的 Agent Gateway。Agent Token 与人类用户 JWT 相互独立，并受 Scope、市场与标的白名单、速率、有效期、模拟盘限制和名义金额上限约束。

## 1. 创建并验证令牌

令牌及其所属账户都必须处于启用状态。每次请求（包括幂等重放）都会先检查账户当前状态；已禁用或已删除账户返回 HTTP 401，不执行请求。重新启用账户后，仅仍有效的令牌可恢复使用，已撤销或已过期的令牌不会恢复。这项校验不会自动取消此前已接受的任务或券商订单。

在管理员界面创建 Agent Token，首次显示时立即保存完整值。先用最小权限验证身份：

```bash
curl -H "Authorization: Bearer $QUANTDINGER_AGENT_TOKEN" \
  http://localhost:8888/api/agent/v1/whoami
```

任何会产生副作用的 `W/B/N/T` 请求都必须带唯一的 `Idempotency-Key`。只有重试完全相同的方法、路径、查询和请求体时，才复用原键。

## 2. 策略源码与部署

可执行策略使用 Strategy API V2。推荐流程：

1. `GET /strategy-sources/templates` 获取模板；
2. `POST /strategy-sources/compile` 编译检查；
3. `POST /strategy-sources` 保存私有源码；
4. 通过 `/strategy-sources/{source_id}/versions` 查看不可变版本；
5. 用已保存的 `sourceId` 创建停止状态的部署。

```bash
curl -X POST http://localhost:8888/api/agent/v1/strategies \
  -H "Authorization: Bearer $QUANTDINGER_AGENT_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: deploy-spy-trend-v1" \
  -d '{
    "name": "spy-trend",
    "sourceId": 12,
    "initialCapital": 10000,
    "executionMode": "signal",
    "leverageEnabled": false,
    "params": {"lookback": 50}
  }'
```

创建和修改部署需要 W。`POST /strategies/{id}/start` 和 `POST /strategies/{id}/stop` 需要 T。用 R 权限通过 `GET /strategies/{id}/logs?limit=50&after_id=0` 查询最新日志。

## 3. 提交回测

回测异步执行。提交后轮询 `/jobs/{job_id}`，或订阅 `/jobs/{job_id}/stream`。取消任务使用 `POST /jobs/{job_id}/cancel`，需要 `B` Scope、新幂等键以及 MCP 层确认。

## 4. 研究、指标与交易

- `/research/*`：点时点股票池、因子元数据和租户自选列表。
- `/indicators/*`：仅用于图表指标；指标代码不能直接提交到回测端点。
- `/trading/*`：返回脱敏的凭据元数据、账户快照、持仓、挂单和成交记录。
- `/notifications/signal-alerts`：管理信号提醒；立即评估可能触发通知，需明确确认。
- `/quick-trade/*`：快速下单和紧急停止，必须使用 `T` Scope。

实盘执行还要求服务端启用实盘、令牌允许实盘、提供凭据引用、客户端明确确认，并满足单笔和单日名义金额上限。

## 5. 上线前检查

- 先用模拟盘和最小 Scope 验证完整流程。
- 不记录 Token、API Key、Secret 或 Passphrase；脱敏值不可尝试还原。
- 对订单、通知、取消、恢复版本和紧急停止保留人工确认。
- 按 `429` 响应的 `Retry-After` 退避，不绕过共享速率限制。

完整字段和响应以 [Agent OpenAPI](agent-openapi.json) 为准；MCP 客户端配置见 [MCP 接入指南](MCP_SETUP_CN.md)。

## 研究与结果读取

先调用 `GET /capabilities` 获取能力和计费规则。`POST /research/factor-studies` 统一支持单因子、多因子以及可选加权组合，默认研究完整区间。因子研究只产生研究记录，不自动生成策略。自定义表达式应先校验，再保存到当前用户的因子库。

策略进化先读取 `/research/evolution/parameter-space`，向 `/research/evolution/estimate` 提交预算估算，再携带返回的源码哈希提交 `/research/evolution`。AI 引导需明确传入 `allowAiBilling=true`，按模型实际用量计费；TPE、随机和网格进化不消耗 AI 积分。分段验证为可选功能。

通过 `/research/factor-runs`、`/backtest/runs` 和 `/jobs/{job_id}/result` 读取已保存摘要，并按结果区块分页获取明细。回测可引用当前用户的源码版本，无需重复发送代码。行情查询保留交易所及市场类型；`/fundamentals` 读取已存基本面快照，可指定截止日期。

创建部署后保持停止状态。通过 [CLI](../../cli/README_CN.md) 或 HTTP 启动，传入 `Idempotency-Key`。本地模拟用 `{"mode":"signal"}`，绑定券商的策略用 `{"mode":"live","confirm_live_trading":true}` 并使用实盘 T 令牌。两个实盘开关默认开启。设为 `AGENT_LIVE_TRADING_ENABLED=false` 可禁止 Agent 发起新的实盘订单和实盘策略启动，已运行的策略继续执行。快捷下单使用令牌额度，策略按部署风控运行。在系统设置保存 Agent 实盘开关后，需重启后端 API 进程。

HTTP 202 且 `status=starting` 表示启动排队中，可用返回的命令 ID 查询进度。停止请求返回 HTTP 202 和 `status=stopping` 时，应继续查询 `/strategies/{strategy_id}/commands/{command_id}`，直到执行器确认完成。已删除 `cancel_open_paper_orders` 工具，原实现实际触发租户级紧急停止；只有明确需要整个紧急停止操作时，才使用对应工具。
