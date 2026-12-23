# QuantDinger 命令行工具

[English](README.md) · [Agent 接入指南](../docs/agent/AGENT_QUICKSTART_CN.md) · [接口定义](../docs/agent/agent-openapi.json)

`qd` 可以在终端或自动化脚本中查行情、读持仓、管理策略和运行回测。需要 Python 3.10 或更高版本，仅使用标准库。可连接 QuantDinger 云端或自建服务，无需安装 MCP 服务。

## 安装与连接

在虚拟环境中运行以下命令。也可以直接使用 `uv tool install quantdinger-cli` 隔离安装。

```sh
python -m pip install -U quantdinger-cli
qd --version
qd --help
```

在 [AI 投研](https://ai.quantdinger.com/#/ai-asset-analysis?connectAI=1) 打开「我的 Agent / MCP / CLI」，创建当前实例的 Agent 令牌。初次验证只需读权限（R）。在隐藏输入提示出现时粘贴令牌，避免把令牌写进命令。

示例使用 QuantDinger 云端。自建用户请换成自己的后端或反向代理地址，例如 `http://127.0.0.1:5000`，不带路径。CLI 自动追加 `/api/agent/v1`，除本机回环地址外只接受 HTTPS。不跟随重定向，不在磁盘上保存凭据。

```powershell
$env:QUANTDINGER_BASE_URL = 'https://ai.quantdinger.com'
qd health
$env:QUANTDINGER_AGENT_TOKEN = [Net.NetworkCredential]::new('', (Read-Host 'Agent token' -AsSecureString)).Password
qd whoami
qd capabilities --json
```

```bash
export QUANTDINGER_BASE_URL=https://ai.quantdinger.com
qd health
read -rsp 'Agent token: ' QUANTDINGER_AGENT_TOKEN </dev/tty && echo
export QUANTDINGER_AGENT_TOKEN
qd whoami
qd capabilities --json
```

`health` 只检查网关连通性。用 `whoami` 确认令牌权限，用 `capabilities` 查看服务器是否支持启动策略及是否开启实盘。只有 `health` 允许匿名请求，`key` 可离线使用。

## 查询和研究

```bash
qd portfolio positions --overview
qd account list
qd account balance --scope live
qd account snapshot 7
qd market price AAPL --market USStock
qd market kline BTC/USDT --interval 1h --limit 50
qd source contract
qd source templates
qd factor list
qd universe list
qd indicator validate --file indicator.py
qd billing usage --page 1
```

`portfolio positions` 默认只列手动持仓。加 `--overview` 查看已保存的组合快照。余额也来自快照，需关注时间与覆盖情况。`account snapshot` 会查询券商。查价格和 K 线时，仅对 /USDT 交易对自动识别加密市场，其他标的请传 `--market`。

CLI 0.2.0 及以上版本配合新版网关，可以只查模拟盘的单个标的。使用本地源码时，在仓库根目录执行 `python -m pip install ./cli` 安装。

```sh
qd account balance --scope paper --symbol NVDA --market USStock --page 1 --json
```

查询资产快照需要读取权限，且令牌的市场和标的范围均不受限。筛选后不返回组合总额。按 `assets.next_page` 翻页，快照尚未生成或覆盖不全时不能据此判断没有持仓。

## 创建、回测、启动和停止

每个新操作先用 `qd key` 生成一个独立请求键并保留。下方使用 PowerShell。Bash 用 `key=$(qd key)`。超时先查状态，重试同一操作须保持键、参数和目标一致。工具不会自动重发写请求。编号请替换为实际返回值。

```powershell
$key = qd key
qd strategy create --file strategy.py --name Demo --capital 10000 --mode paper --key $key
qd strategy get 123
$key = qd key
qd backtest run --strategy 123 --start 2026-01-01 --end 2026-03-31 --key $key --wait
qd backtest result --id 456 --json
qd backtest result 456 --section executions --limit 20
$key = qd key
qd strategy start 123 --mode paper --key $key
qd strategy command 123 42
qd strategy status 123
qd strategy logs 123 --limit 20
$key = qd key
qd strategy stop 123 --confirm --key $key
```

创建后的策略处于停止状态。使用 `--file` 时会先保存源码再创建部署，两次请求分别去重。第二步失败时可用返回的 `saved_source_id` 配合 `--source`，修正参数后换新键再创建。文件使用 UTF-8，传 `-` 可从标准输入读取。

用 `--strategy` 回测会读取部署锁定的源码版本和参数，传 `--params` 会用 JSON 文件中的完整对象替换参数。也可以指定 `--file` 或 `--source`，后者可搭配 `--version-id`。回测可能消耗积分。省略 `--wait` 后可用 `qd job wait JOB_ID --timeout 300` 或 `qd job result JOB_ID` 查结果，等待超时不会取消任务。`backtest batch`、`factor study` 和 `factor benchmark` 用 `--file` 接收接口定义中的 JSON 请求体。

## 连接券商

`--mode paper` 等同于本地 `signal` 模拟，不向券商发单。券商模拟账户和真实账户都使用 `--mode live`，实际环境由绑定的凭据决定。以下操作可能动用真实资金，启动前请核对账户和部署。

```powershell
$key = qd key
qd strategy create --source 12 --name Reviewed --capital 10000 --mode live --credential-id 7 --key $key
qd strategy get 321
$key = qd key
qd strategy start 321 --mode live --confirm-live --key $key
```

启动只使用已保存的模式和账户。`starting` 和 `stopping` 表示排队或处理中。返回命令编号时，用 `qd strategy command 策略编号 命令编号` 查询。停止策略不自动平仓。关闭 Agent 实盘开关会拒绝新的实盘下单和启动请求，已运行的策略与存量订单需单独管理。

- R 用于读取，W 用于保存和编译，B 用于提交和取消研究任务，T 用于启停策略和下单。轮询结果还需要 R。服务端继续检查用户归属和允许列表。
- 实盘需要有 T 权限且明确授权实盘的令牌，并开启 `LIVE_TRADING_ENABLED` 和 `AGENT_LIVE_TRADING_ENABLED`。两个开关默认开启，已有的明确配置优先。在系统设置中保存 Agent 实盘开关后，请重启后端 API 进程。新令牌仍默认仅模拟。
- `qd paper order --help` 查看本地模拟下单，要求仅模拟的 R+T 令牌。`qd trade order --help` 查看券商快捷下单，要求实盘 R+T 令牌、凭据编号和明确确认。令牌的单笔和单日名义金额限制适用于快捷下单，策略按部署配置和交易执行器的风控运行。

## 脚本调用

除 `qd key` 默认输出纯文本外，其他命令默认输出格式化 JSON。任意层级加 `--json` 输出单行 JSON。错误写入标准错误流。退出码 0 表示成功或已受理，2 表示参数或配置错误，3 表示网络或接口错误，4 表示操作失败或轮询超时，130 表示手动中断。成交和运行情况以具体状态为准。`QUANTDINGER_TIMEOUT_S` 设置单次网络请求超时，默认 60 秒。妥善保管包含持仓、源码和日志的输出。

## 本地开发

在 QuantDinger 仓库根目录执行 `uv tool install ./cli` 或 `python -m pip install ./cli`。从源码测试时，将 `PYTHONPATH` 设为 `cli/src`，执行 `python -m unittest discover -s cli/tests`。
