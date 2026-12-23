# MCP 接入指南

QuantDinger MCP Server 将 Agent Gateway 封装为 Agent 可调用的工具；REST API 仍是服务端事实来源。

## 前置条件

- QuantDinger 已启动，使用实际后端地址（例如 `http://localhost:8888`）。
- 已在管理界面创建 Agent Token，并只授予任务需要的 Scope。
- 本机有 Python 3.10+ 和 `pip`（使用仓库源码开发时可改为可编辑安装）。

## 安装与环境变量

**MCP 0.9.0，共 80 个工具**，已[发布到 PyPI](https://pypi.org/project/quantdinger-mcp/0.9.0/)。安装或升级：

```bash
python -m pip install --upgrade "quantdinger-mcp==0.9.0"
```

也可使用 `pipx install 'quantdinger-mcp==0.9.0'` 创建独立安装环境，或用 `uvx quantdinger-mcp==0.9.0` 直接运行。安装当前源码时，从仓库根目录运行 `python -m pip install ./mcp_server`；开发时使用 `python -m pip install -e './mcp_server[dev]'`。新增工具还需要后端和任务进程部署对应更新。

使用新版只读视图前，请先更新 Agent Gateway。可用 `runtime_overview(view="assets", scope="paper", symbol="00700.HK", market="HKStock")` 查询单个模拟持仓。旧后端忽略参数时，MCP 会提示 501 兼容性错误。原有无参数调用保持兼容。

```text
QUANTDINGER_BASE_URL=http://localhost:8888
QUANTDINGER_AGENT_TOKEN=qd_agent_xxx
```

默认运行 `quantdinger-mcp` 使用 `stdio` 传输。Base URL 不要附加 `/api/agent/v1`。PowerShell 使用 `$env:变量名 = '值'` 设置环境变量。

## 客户端配置

大多数支持 MCP 的客户端可使用以下配置：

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

不要把真实 Token 提交到代码仓库。客户端支持密钥存储或环境注入时，应优先使用。

如果客户端找不到命令，将 `command` 改为对应 Python 环境中 `quantdinger-mcp` 可执行文件的绝对路径。升级后重启 MCP 客户端进程。

## 远程传输

如需网络访问，可将 `QUANTDINGER_MCP_TRANSPORT` 设置为 `sse` 或 `streamable-http`，并按需配置 `QUANTDINGER_MCP_HOST`、`QUANTDINGER_MCP_PORT`。

监听非回环地址时，服务端要求独立的 `QUANTDINGER_MCP_AUTH_TOKEN`（至少 32 个字符），并要求配置外部可访问的 HTTPS 地址 `QUANTDINGER_MCP_PUBLIC_URL`。可信代理的特殊配置见 MCP README。两类凭据职责不同：

- `QUANTDINGER_MCP_AUTH_TOKEN` 保护 MCP 网络入口；
- `QUANTDINGER_AGENT_TOKEN` 标识并限制上游 QuantDinger 租户权限。

## 验收清单

1. 客户端能发现 QuantDinger 工具。
2. 依次调用 `check_health`、`whoami`、`get_capabilities`，分别检查服务、令牌权限和后端功能支持。
3. 先以只读或模拟盘流程验证；实盘 Token 不应授予无关 Scope。
4. 对写入、回测、通知、交易类工具使用唯一幂等键，并保留人工确认。

## 支持的工作流程

- 市场/资产搜索、报价、K 线、已存储基本面以及时点标的池查询。
- `submit_factor_study` 统一单因子、多因子和加权组合研究；自定义因子表达式校验、保存与归档。
- 策略参数发现、预算估算、AI/TPE/随机/网格进化；默认完整区间，可选分段验证。
- Strategy API V2 编译、源码与版本管理、创建停止状态的部署、普通策略回测。
- `submit_backtest_batch` 在相同日期和费用设置下回测 1–20 组明确参数，逐候选按普通回测价格计费。
- `get_backtest_evidence` 读取冻结源码、参数、数据覆盖与执行设置；筛选历史并用 `compare_backtest_runs` 对比自己的记录，不会重新执行回测。
- 任务等待、取消、因子与回测历史、结果分段分页读取。
- 账户/订单/持仓查看、信号通知、经确认的停止命令、闪电下单和紧急停止。
- AI 模型价格与个人实际用量查询。因子研究和非 AI 进化不收研究/进化积分；AI 引导按实际用量计费，普通回测使用独立配置价格。

不提供策略启动、因子自动生成策略、财报或 K 线同步工具。完整清单、权限与示例见 [MCP 中文 README](../../mcp_server/README_CN.md)。精确 MCP 参数以 `tools/list` 为准；HTTP 字段与权限以 [Agent OpenAPI](agent-openapi.json) 为准。
