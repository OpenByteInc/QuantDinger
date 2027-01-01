# Strategy API V2 策略开发指南

> 当前方德期货仅开放手动交易；期货自动策略下单暂时关闭。下文点值与合约映射说明保留供后续接入。

> 适用范围：当前 QuantDinger 可执行策略契约 Strategy API V2
> 面向读者：第一次编写策略的用户、指标转策略用户，以及需要同时覆盖回测与实盘的策略开发者

QuantDinger 只有一套当前可执行的 Python 策略契约：**Strategy API V2**。同一份源码会编译成策略清单，并由回测和实盘运行时共享标的、订阅、事件模型、订单意图、组合记账和保护规则。

策略源码拥有市场、标的、周期、调度和交易逻辑。单周期是默认模式；只有策略逻辑明确需要跨周期确认时，源码才声明多个周期。运行面板只提供日期、初始资金、交易成本、源码允许范围内的杠杆，以及用户参数；它不能改写源码声明的市场、标的或周期。

图表指标是另一种产物。指标中的 plots、signals 和 layers 不能下单，必须先转换成 Strategy API V2。

---

## 1. 快速开始：最小可运行策略

~~~python
"""SPY 20-Day Moving Average
Trades a long-only SPY regime from completed daily bars.
"""

# @param period int 20 Moving-average period range=5:100:5
# @param target_pct float 0.95 Target portfolio weight range=0.1:1.0:0.05


def initialize(context):
    g.symbol = "USStock:SPY"
    context.set_universe([g.symbol])
    context.subscribe(
        frequency="1d",
        fields=["open", "high", "low", "close", "volume"],
    )
    context.set_warmup(120)
    context.set_benchmark("USStock:SPY")


def handle_data(context, data):
    period = int(context.params.get("period", 20))
    target_pct = float(context.params.get("target_pct", 0.95))

    bars = get_history(
        period + 1,
        "1d",
        "close",
        g.symbol,
    )
    if len(bars) < period:
        return

    price = float(bars["close"].iloc[-1])
    average = float(bars["close"].tail(period).mean())
    position = get_position(g.symbol)
    desired = target_pct if price > average else 0.0

    if desired > 0 and position.amount <= 0:
        order_target_percent(
            g.symbol,
            desired,
            reason="ma_long_entry",
            stop_loss_pct=0.05,
        )
    elif desired == 0 and position.amount > 0:
        order_target_percent(
            g.symbol,
            0.0,
            reason="ma_long_exit",
        )
~~~

运行步骤：

1. 在策略 IDE 新建脚本并粘贴源码。
2. 保存源码。
3. 调用验证或在界面点击验证，确认编译清单正确。
4. 如果想先回测，可选择日期、初始资金、手续费、滑点和参数，再检查成交、已平仓交易、订单审计、权益曲线和持仓快照。
5. 自用策略无需回测，可直接配置运行。新建的策略默认停止，需单独启动。发布到策略市场仍要求当前代码至少成功回测一次。

回测指标使用完整模拟数据计算。新保存的结果及图表响应按小时精简日内净值和基准曲线，每条曲线在整个回测期内最多保留 512 个点。净值曲线保留首尾、极值、最大回撤峰谷以及首次净值降至零或以下的边界。时间对齐的基准曲线使用相同采样时刻。图表会省略部分区间内波动，分析时请使用回测报告中的指标。

---

## 2. 编译器硬性要求与编写规范

编译器硬性要求：

- 源码非空且能在安全沙箱中执行。
- 必须定义 <code>initialize(context)</code>。
- <code>initialize</code> 必须通过 <code>context.set_universe(...)</code> 声明静态标的、指数或命名股票池。
- 如果未显式订阅，编译器会创建默认日线订阅；教程仍建议始终显式调用 <code>context.subscribe</code>。
- 必须存在 <code>handle_data</code>、<code>on_rebalance</code>，或至少注册一个定时回调。
- 杠杆策略必须满足 Crypto swap 专用规则。

项目编写规范还要求：

- 文件以三引号 docstring 开头；第一行是策略名称，后续说明标的、信号、调度和风控。
- 标识符和源码注释使用英文。
- 参数和交易原因使用稳定、可审计的名称。
- 禁止未来数据、隐式反手、无界加仓和不受控仓位。

<code>initialize</code> 在编译/清单发现阶段执行，用于声明配置和初始化 <code>g</code>。不要在这里请求行情、读取真实仓位或下单。

与编译器直接相关的重要 API 规则：

- <code>initialize</code> 内不能读取 <code>context.params</code>；应在处理器或定时回调中读取。
- <code>get_history</code> 以数量为第一个参数，并使用 <code>field</code>：<code>get_history(count, frequency, field, symbol)</code>。不要向它传 <code>fields=</code>。
- <code>data.history</code> 是另一套接口：<code>data.history(symbols, count, fields)</code>。
- 单标的历史返回 DataFrame，多标的历史返回 DataFrame 字典。
- <code>get_position</code> 返回 Position 对象，不是字典。
- pandas DataFrame 或 Series 不能直接作为布尔条件；应使用 <code>len(...)</code>、<code>.empty</code>、<code>.any()</code> 或 <code>.all()</code>。
- 未定义的平台 API 和不支持的参数会在验证阶段直接拒绝，避免到实盘才失败。

---

## 3. 源码拥有的策略清单

编译后清单包含：

- API 版本与源码哈希；
- CTA 或 portfolio 类型；
- 静态/动态 universe；
- 订阅标的、全部周期、驱动周期和字段；
- 定时任务；
- benchmark；
- 生命周期处理器；
- 因子和基本面依赖；
- warm-up 数量；
- 是否允许杠杆及最大杠杆；
- 自定义 metadata。

验证接口：

~~~http
POST /api/strategies/verify
Content-Type: application/json

{"code": "...complete Strategy API V2 source..."}
~~~

成功响应会返回 <code>valid: true</code> 和 manifest。部署前必须重新验证最终保存的源码，不要只验证早期草稿。

---

## 4. 标的规范

推荐使用规范标的：

| 市场 | 示例 |
| --- | --- |
| A 股 | <code>CNStock:600519.SH</code> |
| 美股 | <code>USStock:MSFT</code> |
| 港股 | <code>HKStock:00700.HK</code> |
| Gate 股票通道港股 | <code>Crypto:00700/HKD@gate:spot</code> |
| Gate 股票通道美股 | <code>Crypto:AAPL/USD@gate:spot</code> |
| Binance 港股股票永续 | 当前产品目录返回时使用 <code>Crypto:HK0700/USDT@binance:swap</code> |
| Crypto 现货 | <code>Crypto:BTC/USDT@spot</code> |
| 指定交易所 Crypto 现货 | <code>Crypto:BTC/USDT@okx:spot</code> |
| Crypto 永续 | <code>Crypto:BTC/USDT@swap</code> |
| 指定交易所 Crypto 永续 | <code>Crypto:BTC/USDT@okx:swap</code> |
| 外汇 | <code>Forex:EUR/USD</code> |
| 期货 | <code>Futures:ES</code> |
| 莫斯科交易所 | <code>MOEX:SBER</code> |

系统也会规范化部分别名，例如 <code>600519.XSHG</code> → <code>CNStock:600519.SH</code>、<code>BTCUSDT</code> → <code>BTC/USDT</code>。

在明确的港股市场上下文中，纯数字和 HK 前缀别名会统一为五位数字加 <code>.HK</code>。动态股票池成分在行情、策略回调、部署校验和执行中使用同一标识，重复别名合并时保留历史成分区间，不改写公共股票池的原始记录。该规范化不适用于 Crypto 通道的股票产品或期货合约。

该规则覆盖所有 HKStock 股票池：恒生指数（<code>hk_hsi</code>）、恒生科技（<code>hk_tech30</code>）、国企指数（<code>hk_china_enterprises50</code>）、港股通（<code>hk_stock_connect</code>）、ETF（<code>hk_etf</code>）、自定义池及自选列表。股票池和指数仍按时间解析成分；历史行情、因子、持仓和下单均原样使用 <code>get_universe_stocks()</code> / <code>get_index_stocks(...)</code> 返回的规范标识，不截掉市场前缀或 <code>.HK</code>，也不将当前成分硬编码为固定列表。统一标识不会补造历史数据、放宽券商支持范围或绕过每手股数校验。<code>USStock:BRK.B</code> 等美股类别代码保持不变。产品目录的底层股票元数据可以保留 <code>00700</code>，但不能用它替换交易所产品的执行标识。

券商交易的证券统一使用 <code>Market:Symbol</code> 作为策略层规范身份。<code>USStock</code>、<code>HKStock</code>、<code>CNStock</code>、<code>Forex</code>、<code>Futures</code> 和 <code>MOEX</code> 标的后面不要添加 <code>@NASDAQ</code>、<code>@NYSE</code>、<code>@HKEX</code> 或 <code>@spot</code>。运行时会把券商、上市地点等执行元数据单独保存。普通 Crypto 策略源码只使用产品类型后缀 <code>@spot</code> 或 <code>@swap</code>；创建实盘部署时由所选账户凭证提供执行交易所，平台再解析该交易所上的对应产品。只有主动锁定交易所路由，或保留产品目录返回的交易所专属产品时，才使用 <code>@venue:market_type</code>。一旦源码显式指定交易所，该交易所就是数据和执行身份的一部分，系统不能静默替换。

为避免歧义，生产策略应写完整市场前缀。Crypto 未写市场类型时默认为 spot。只有 swap 可以启用合约杠杆。能够解析市场名称并不代表一定有数据或支持实盘，实盘支持范围见第 18 节。

### 交易所股票产品：保留完整交易标的

Gate 港股腾讯使用 <code>Crypto:00700/HKD@gate:spot</code>，Gate 美股苹果使用 <code>Crypto:AAPL/USD@gate:spot</code>。这里的 <code>Crypto</code> 是系统内的交易所路由命名空间，并不表示底层资产一定是加密货币。Gate 股票目录按以下属性记录这两类标的：

| 字段 | 腾讯 | 苹果 |
| --- | --- | --- |
| market / symbol | <code>Crypto</code> / <code>00700/HKD</code> | <code>Crypto</code> / <code>AAPL/USD</code> |
| exchange_id / market_type | <code>gate</code> / <code>spot</code> | <code>gate</code> / <code>spot</code> |
| asset_class / product_type / api_family | <code>equity</code> / <code>direct_equity</code> / <code>stock</code> | <code>equity</code> / <code>direct_equity</code> / <code>stock</code> |
| underlying_market / underlying_symbol | <code>HKStock</code> / <code>00700</code> | <code>USStock</code> / <code>AAPL</code> |

筛选时选择交易所 **Gate**、市场类型 **Spot**、产品类型 **Direct Equity**（中文界面显示“交易所股票”，英文显示“Exchange stock”，接口值为 <code>direct_equity</code>），然后搜索 <code>00700</code> 或 <code>AAPL</code>，选择目录返回的准确标的。

其他交易所使用不同的产品契约。Binance bStocks（例如目录确认的 <code>Crypto:NVDAB/USDT@binance:spot</code>）使用 <code>tokenized_equity / spot / spot</code>；Binance 港股股票永续（例如 <code>Crypto:HK0700/USDT@binance:swap</code>）使用 <code>stock_perpetual / swap / swap</code>，只有权威元数据确认港股底层时才映射到 HKStock。两者都不代表直接持有股票。OKX 和 Bybit 可以提供 <code>tokenized_equity / spot / spot</code> 与 <code>stock_perpetual / swap / swap</code>；Bitget Reality 使用 <code>tokenized_equity / spot / reality</code>，并支持目录确认的股票永续。HTX 在没有可靠产品标记和执行契约前关闭股票产品识别。

不能只凭 ticker 猜测产品。产品目录必须提供交易所、市场类型、产品类型、API family、原生 instrument ID、币种和可用的底层身份，策略必须完整保留。如果底层地区未知或系统不支持，因子和基本面保持不可用，不能默认为美股数据。

如果只是研究、因子筛选，或通过传统证券账户交易，则在港股分类添加 <code>HKStock:00700.HK</code>，在美股分类添加 <code>USStock:AAPL</code>。它们与 Gate 通道标的具有不同的执行身份：普通 HKStock 或 USStock 标的不能直接交给 Gate 账户下单，也不能把研究标的静默转换为交易所订单。

Universe、历史数据读取和下单都必须保留选中的交易所完整标识。保留 <code>00700/HKD</code>、<code>AAPL/USD</code> 或目录确认的永续标的，不能删除前导零、替换币种、改为底层股票标识或更换交易所/API family。交易所股票现货仍然只做多，不能调用 <code>allow_leverage</code>。股票永续遵守 Crypto swap 契约：声明方向 metadata；<code>one_way</code> 省略 <code>position_side</code>，分腿模式显式传递；只有源码调用 <code>context.allow_leverage(max_leverage=N)</code> 后才允许配置杠杆。

直接股票、代币化股票、股票永续和普通加密产品的类型由有效产品目录决定，不能只按 ticker 名称猜测。历史行情适配器可以读取目录确认的底层股票市场数据，但不会改变策略的执行标的。策略代码仍使用 Strategy API V2，不应自行请求交易所、券商或行情源 API。编译通过不代表可以立即实盘；部署还会核对产品目录、产品类型/API 通道、交易所、账户能力、交易状态、下单规则与币种。

~~~python
"""Gate Hong Kong Equity SMA Example
Uses the selected Gate stock instrument with bounded long-only exposure.
"""

def initialize(context):
    g.symbol = "Crypto:00700/HKD@gate:spot"
    context.set_universe([g.symbol])
    context.subscribe(frequency="1d")
    context.set_warmup(30)
    context.set_metadata(direction_mode="long_only")

def handle_data(context, data):
    bars = get_history(21, "1d", "close", g.symbol)
    if len(bars) < 20:
        return
    bullish = float(bars["close"].iloc[-1]) > float(bars["close"].tail(20).mean())
    position = get_position(g.symbol)
    if bullish and position.amount <= 0:
        order_target_percent(g.symbol, 0.2, reason="sma_entry", stop_loss_pct=0.03)
    elif not bullish and position.amount > 0:
        order_target_percent(g.symbol, 0.0, reason="sma_exit")
~~~

---

## 5. 静态和动态 universe

静态单标的：

~~~python
context.set_universe(["USStock:SPY"])
~~~

静态多标的：

~~~python
context.set_universe([
    "USStock:AAPL",
    "USStock:MSFT",
    "USStock:NVDA",
])
~~~

指数 universe：

~~~python
context.set_universe(index="INDEX:SP500")
members = get_index_stocks("INDEX:SP500")
~~~

平台命名股票池：

~~~python
context.set_universe(pool="sp500")
members = get_universe_stocks()
~~~

动态 universe 在每个历史时点解析当时成分，避免直接把今天的成分复制进历史回测。不要把 pool 成分硬编码进源码。

使用动态 universe、多个静态标的或 <code>on_rebalance</code> 时，清单通常分类为 portfolio；单一静态标的通常分类为 CTA。

---

## 6. 订阅、预热和 benchmark

~~~python
context.subscribe(
    frequency="1d",
    fields=["open", "high", "low", "close", "volume"],
)
context.set_warmup(260)
context.set_benchmark("USStock:SPY")
~~~

要点：

- 周期写在源码中，例如 <code>1m</code>、<code>5m</code>、<code>1h</code>、<code>4h</code>、<code>1d</code>、<code>1w</code>。
- <code>daily</code>、<code>day</code>、<code>d</code> 等别名会规范化为 <code>1d</code>。
- 未指定 symbols 时，订阅当前 universe。
- <code>set_warmup</code> 告诉数据服务在回测开始日前额外获取历史数据；它不代表策略可以跳过 <code>len(bars)</code> 检查。
- benchmark 只用于对比收益，不会自动交易。
- 最多可声明 8 个不同周期。当前原生支持 <code>1m</code>、<code>3m</code>、<code>5m</code>、<code>15m</code>、<code>30m</code>、<code>1h</code>、<code>4h</code>、<code>1d</code> 和 <code>1w</code>。
- 5 分钟、15 分钟、30 分钟可以和小时线、日线、周线同时用于一个策略。周线统一写成小写 <code>1w</code>；月线目前不是 Strategy API V2 原生周期。

### 6.1 原生多周期

多周期是一项可选能力，不是所有策略或机器人必须采用的模式。普通策略默认只声明并读取一个周期；只有用户或原策略明确要求跨周期验证时，才增加相应订阅。网格、定投等不依赖跨周期信号的机器人不会因为这项能力自动增加周期。

同一策略可以独立订阅并读取多个周期。每个周期由数据服务单独加载，不会从最细周期在策略内临时拼接。下面示例用 1 分钟金叉作为入场事件，并用已完成的 1 小时均线多头状态进行确认：

~~~python
def initialize(context):
    g.symbol = "Crypto:BTC/USDT@swap"
    context.set_universe([g.symbol])
    context.subscribe(frequency="1m")
    context.subscribe(frequency="1h")
    context.set_warmup(62)


def handle_data(context, data):
    bars_1m = get_history(32, "1m", "close", g.symbol)
    bars_1h = get_history(52, "1h", "close", g.symbol)
    if len(bars_1m) < 31 or len(bars_1h) < 50:
        return

    close_1m = bars_1m["close"]
    fast_now = float(close_1m.tail(10).mean())
    fast_prev = float(close_1m.iloc[:-1].tail(10).mean())
    slow_now = float(close_1m.tail(30).mean())
    slow_prev = float(close_1m.iloc[:-1].tail(30).mean())
    golden_cross = fast_prev <= slow_prev and fast_now > slow_now
    death_cross = fast_prev >= slow_prev and fast_now < slow_now
    hourly_bullish = float(bars_1h["close"].tail(20).mean()) > float(
        bars_1h["close"].tail(50).mean()
    )
    amount = float(get_position(g.symbol).amount or 0.0)
    if amount <= 0 and golden_cross and hourly_bullish:
        order_target_percent(g.symbol, 0.95, reason="one_minute_cross_hourly_confirmed")
    elif amount > 0 and (death_cross or not hourly_bullish):
        order_target_percent(g.symbol, 0.0, reason="cross_or_hourly_filter_exit")
~~~

多周期运行规则：

- 最细的已订阅周期自动成为 <code>drivingFrequency</code>。上例每根已完成 1 分钟 K 线驱动一次 <code>handle_data</code>；声明顺序不会改变驱动周期。
- <code>get_history(..., frequency, ...)</code> 会路由到该周期的独立历史帧。请求未订阅周期会报 <code>strategyV2.frequencyNotSubscribed</code>，不会静默回退到其他周期。
- 高周期 K 线只有在其收盘时间不晚于当前驱动 K 线的收盘时间时才可见。例如 08:00 开始的 4 小时 K 线，要到 12:00 后才能参与信号。
- <code>set_warmup(n)</code> 对每个已订阅周期都请求至少相应的预热窗口；策略仍须分别检查每个 DataFrame 的长度。
- 回测日期范围必须同时满足所有周期的数据源限制；任一必需周期缺失的标的不会以不完整周期集合继续运行。
- 各数据源的历史深度限制仍分别生效。分钟线通常比日线、周线保留时间短，所以 <code>5m + 1w</code> 虽然是合法组合，回测区间仍可能需要按 5 分钟数据的可用范围缩短；加密货币、股票和外汇数据源的历史深度也可能不同。
- 加密货币历史行情包含回测开始前的预热窗口，并按各接口允许的单页上限分页获取。单次请求的根数上限不是整个回测的根数上限。Bitget 历史请求使用 V3 历史接口，每页最多 100 根，单页查询时间跨度不超过 90 天。
- 分页不能突破交易所实际保留的历史范围。当前适配器只能从 HTX 现货接口取得最近 2000 根 K 线；HTX USDT 永续则使用首尾都包含的 <code>from</code>/<code>to</code> 历史分页。历史不完整时会拒绝使用；对于明确指定交易所的标的，不会改用最新一页或其他交易所的行情代替。
- 清单中的 <code>primaryFrequency</code> 为首个声明周期的兼容字段；调度、执行时钟和绩效年化使用 <code>drivingFrequency</code>。
- <code>data.history(..., frequency="4h")</code>、<code>data.current(..., frequency="4h")</code>、<code>indicator(..., frequency="4h")</code> 和 <code>factor(..., frequency="4h")</code> 同样支持显式周期。<code>data[symbol]</code> 默认使用驱动周期。

当用户明确要求跨周期确认时，可以用高周期过滤趋势、低周期确认入场，并让下单条件保持幂等。因为 <code>handle_data</code> 按最细周期运行，不能把“高周期多头”直接写成每个低周期 bar 都无条件加仓。“高周期处于多头排列”和“高周期刚刚发生金叉”是不同条件；策略和 AI 必须按用户原意实现，不能相互替换。

AI 生成策略同样遵守这份契约：用户只给出一个周期时必须保持单周期，不得主动添加确认周期；用户明确给出多个周期时，生成和修复流程必须保留全部订阅，不能只挑一个周期、用最低周期自行重采样，或把全部历史读取改写成驱动周期。

---

## 7. 生命周期与调度

支持的处理器：

~~~python
def initialize(context):
    pass

def before_trading_start(context, data):
    pass

def handle_data(context, data):
    pass

def on_rebalance(context, panel):
    pass

def after_trading_end(context, data):
    pass
~~~

定时任务：

~~~python
def initialize(context):
    context.set_universe(["USStock:SPY"])
    context.subscribe(frequency="5m")
    run_daily(rebalance, time="09:35")
    run_weekly(weekly_review, weekday=1, time="09:40")
    run_monthly(monthly_rebalance, monthday=1, time="09:45")
~~~

规则：

- <code>weekday</code> 使用 1–7，1 为星期一。
- 月度日期超出当月天数时会落在当月最后一天。
- 回测中，日线及更低频率下的具体 <code>time</code> 不用于制造不存在的盘中 bar。实盘定时任务使用独立时钟，无新 bar 时也可使用最新已确认数据执行。
- 回调推荐签名为 <code>callback(context, data)</code>；运行时也会适配只接收 context 的函数。
- portfolio 策略如果没有定时任务，会调用 <code>on_rebalance</code>。
- 回测会在每个事件时间戳调用 <code>before_trading_start</code> 和 <code>after_trading_end</code>。实盘只会在新处理的 bar 进入新日历日期时调用 <code>before_trading_start</code>；当前实盘运行时不会调用 <code>after_trading_end</code>。实盘关键收盘逻辑应放在 <code>handle_data</code> 或定时任务中。

实盘定时任务按用户配置的时区解释。如果用户没有设置时区，则依次回退到服务器 <code>TZ</code> 和 UTC。应明确设置用户时区，并按交易所交易时段验证调度。回测时间来自行情数据时钟，依赖精确盘中时间前必须确认回测与实盘时区一致。

实盘定时任务使用独立时钟，即使没有新 K 线也能使用最新已确认的数据执行；回测不会为日线等低频数据虚构盘中 K 线。全新会话不会补执行此前的计划；恢复已有会话时，只在计划时间后的五分钟内补执行，包含跨午夜的情况，过期计划跳过。即使未开启 <code>PERSIST_RUNTIME_STATE</code>，也会保存定时执行游标。自动生成的订单编号按计划发生时间和回调区分，组合调仓批次按计划发生时间区分，不再共用日 K 线时间；用户自定义客户端订单编号保持原有语义。夏令时切换中，不存在的本地时间顺延至首个有效时间，重复时间使用第二次出现。回调失败时丢弃本次求值中未提交的订单，不推进定时游标；用户状态的修改不会自动回滚。

---

## 8. 最重要的时间语义

回测只向策略暴露当时可见的数据：

1. 进入新 bar 时，先执行上一 bar 收盘后排队的订单，成交参考当前 bar 开盘。
2. <code>before_trading_start</code> 和到期的定时回调只看到前一根及更早的数据；其订单可以在当前开盘处理。
3. 然后当前 bar 变为可见，调用 <code>handle_data</code>。
4. <code>handle_data</code> 根据当前已完成 bar 产生的订单排队到下一根 bar 开盘。
5. <code>after_trading_end</code> 同样能看到当前 bar；其新订单也等待下一根 bar。

因此，“收盘确认、下一开盘成交”是默认的无未来执行模型。不要用负 shift 或未来行把成交提前。

实盘会对每根已收盘 bar 只处理一次，并在当前会话存活期间保留 <code>g</code> 状态。重复收到同一根 bar 不应重复触发策略。组合策略的 K 线游标与定时游标一样，独立于用户状态保存，恢复会话时不会再次调仓同一根 K 线。用户 <code>g</code> 状态仍需显式开启，见第 9 节。如果检查点早于订单入队，数据库批次保护仍会阻止重复提交；中断时未入队的部分需要核查，不重放历史订单。

### 已完成 K 线与实时价格的边界

- <code>get_history</code>、<code>data.current</code>、<code>data.history</code> 和指标函数看到的最后一行必须是已经完成的 K 线。实时成交价或 mark price 不能回写、覆盖或延长这根 K 线的 OHLC。
- 均线、突破、形态、因子和其他入场/加仓信号只能根据已完成 K 线计算，保证回测、实盘和重启重放具有相同语义。
- 实时价格仅供止损、止盈、追踪止损和权益风控使用；它不能把一根尚未收盘的 K 线伪装成完成 bar，也不能改变已经确认的策略信号。
- 多周期策略对每个周期分别执行已完成 K 线约束；低周期推进不会提前暴露仍在形成中的 4 小时线或日线。
- 运行时会统一过滤未收盘 K 线。策略源码不要自行删除最后一行、用本机时间猜测收盘，或把实时价格写入 OHLC；这些补丁会破坏回测、重启重放和实盘的一致性。
- K 线边界遵循所选交易所的日线时区和周线起点。闭合事件仅用于唤醒运行时，不代表行情源已经发布最终 K 线；运行时会逐一检查所有订阅周期的最新必需 K 线，尊重行情源显式闭合确认，缺失时重试而不推进信号处理进度。仅有报价正常不能清除 K 线数据故障。
- 美股和港股遵循交易日历、节假日、提前收市、夏令时及港股午休；日线和周线保留收市后 15 分钟的数据等待时间。聚合 K 线必须包含该交易时段内全部应有的子 K 线，不能跨缺口拼接，也不能把固定 5 根日线当作自然周。加密交易所的股票永续合约和代币化股票遵循所在交易所的 K 线日历，不套用标的股票市场的休市日历。
- 行情恢复不会补发历史实盘订单；已确认 K 线的去重仍然有效，K 线契约版本变更后不复用旧版行情缓存。
- 如果产品以后提供独立的逐 tick 策略契约，应使用单独的 API、回测模型和文档；不要在普通 Strategy API V2 源码中自行模拟。

---

## 9. context、data 和 g

常用 context 字段：

| 字段 | 含义 |
| --- | --- |
| <code>context.params</code> | 本次运行参数 |
| <code>context.current_dt</code> | 当前事件时间 |
| <code>context.previous_trading_date</code> | 上一个事件时间 |
| <code>context.portfolio.starting_cash</code> | 初始资金 |
| <code>context.portfolio.available_cash</code> | 可用现金 |
| <code>context.portfolio.total_value</code> | 当前总权益 |
| <code>context.portfolio.positions</code> | 当前持仓字典 |
| <code>context.data</code> | 数据视图 |

Strategy API V2 实盘中的 `total_value` 按部署的历史累计策略账本计算，包含已记录的交易费用、资金费、经纪商流水和浮动盈亏。新的运行批次不会把净值恢复为 `starting_cash`。百分比目标和开仓预算检查使用当前策略净值，而非共用交易所账户的余额。核算边界见[策略净值与共用账户](LIVE_TRADING_SAFETY_CN.md#策略净值与共用账户)。

<code>data.current(symbol, field, frequency="1h")</code> 读取当前可见值；<code>data.history(symbols, count, fields, frequency="4h")</code> 读取指定周期历史；<code>data[symbol]</code> 返回驱动周期的当前可见 DataFrame。

<code>is_trade()</code> 用于定时回调中的事件过滤：当前事件时间戳只要存在于至少一个已订阅数据帧就返回 <code>True</code>，否则返回 <code>False</code>。它判断的是“当前事件是否有可交易数据”，不是交易所是否开市、账户是否可下单或产品是否暂停；这些实盘资格仍由部署和执行层校验。

跨回调状态放在 <code>g</code>：

~~~python
def initialize(context):
    g.last_signal = ""
    g.rebalance_count = 0
~~~

不要把用户状态放在文件、数据库或模块外部全局服务中。<code>g</code> 是单次运行的策略状态空间。

### 跨重启状态

默认情况下，<code>g</code> 只在当前进程的多个回调之间保留；会话重启后会重新执行 <code>initialize</code>。如果策略无法仅根据仓位和订单状态重建运行周期，应显式开启状态快照：

~~~python
PERSIST_RUNTIME_STATE = True
~~~

等效部署参数是 <code>persist_runtime_state=true</code>。开启后，运行时会保存支持的 <code>g</code> 值、调度时钟、客户端订单状态和最近离场原因。无论是否开启，快照都会单独保存保护引擎状态和最后处理过的 K 线时间。恢复同一运行批次时，已记录的 K 线不会再次触发同一轮处理。旧快照可能没有这个时间，意外中断也可能发生在快照写入前。请保持持久化数据可用 JSON 表示，重启后仍需核对实际仓位与订单，并对提交做幂等处理。

---

## 10. 参数

~~~python
# @param fast_period int 20 Fast moving-average period range=2:100:1
# @param slow_period int 50 Slow moving-average period range=3:250:1
# @param target_pct float 0.95 Target weight values=0.5,0.75,0.95
# @param enabled bool true Enable entries
~~~

读取：

~~~python
fast_period = int(context.params.get("fast_period", 20))
slow_period = int(context.params.get("slow_period", 50))
target_pct = float(context.params.get("target_pct", 0.95))
enabled = bool(context.params.get("enabled", True))
~~~

声明默认值和代码回退值必须一致。参数面板把用户值放入 <code>context.params</code>；若没有用户值，代码回退值是最后保障。

标的、市场、周期和杠杆许可属于源码契约，不要把它们伪装成可由运行面板任意覆盖的普通参数。

---

## 11. 历史数据、因子和基本面

单标的历史：

~~~python
bars = get_history(
    60,
    "1d",
    ["open", "high", "low", "close", "volume"],
    "USStock:SPY",
)
~~~

一个标的返回 DataFrame；多个标的返回以规范标的为键的 DataFrame 字典：

~~~python
frames = data.history(
    ["USStock:AAPL", "USStock:MSFT"],
    count=30,
    fields=["close", "volume"],
)
~~~

技术指标和因子：

~~~python
rsi_value = factor("rsi", g.symbol, period=14)
macd = indicator("MACD", g.symbol, fastperiod=12, slowperiod=26, signalperiod=9)
supertrend = indicator("talib:SUPERTREND", g.symbol, timeperiod=10, multiplier=3.0)
trend_direction = factor("talib:SUPERTREND", g.symbol, timeperiod=10, output="trend")
scores = get_factors(symbols, ["momentum_20", "volatility_20"])
~~~

TA-Lib 0.8.1 指标在生成代码、因子库和因子投研中使用明确的 <code>talib:</code> 命名空间。当平台原生因子与 TA-Lib 存在同名指标时，这一规则可以保持原有策略行为稳定。多输出指标可在 <code>factor</code> 调用中通过 <code>output</code> 选择结果；<code>indicator</code> 会返回全部输出列。0.8.1 因子目录共包含 201 个函数，其中新增 40 个，包括 <code>SUPERTREND</code>、<code>KDJ</code>、<code>HMA</code>、<code>VWAP</code>、<code>DONCHIAN</code> 和 <code>PERCENTRANK</code>。

### 自定义公式因子

“因子库 → 新建因子”直接提供编写契约与三个可用示例。这是受限表达式语言，不是 Python/Pine 脚本。只写一条公式，最多 2000 字符、120 个语法树节点，例如：

```text
momentum(period=lookback) / max(realized_volatility(period=vol_window), floor)
```

默认参数为 `{"lookback":20,"vol_window":20,"floor":0.0001}`，只接受有限数值或布尔值，名称须为合法变量名。OHLCV 字段是当前 K 线的标量，历史通过已注册因子读取。参数必须具名，不能写 `momentum(20)`；扩展库使用 `factor("talib:RSI", timeperiod=14)` 或 `factor("qlib:alpha158:IMAX20")`，公式内部不传标的。输出必须是一个有限数值，布尔转为 0/1。数学函数包括 `abs`、`min`、`max`、`log`、`log1p`、`sqrt`、`clip`；禁止导入、赋值、循环、属性、下标、文件/网络访问和嵌套自定义因子。

验证只检查结构、依赖、参数声明和最低历史长度，不验证实际行情数据或盈利能力。保存后的私有因子当前列为组合/横截面策略使用；通过“复制调用”取得所属账户的 `custom:<id>` 调用。运行环境兼容不代表数据就绪：VWAP 等额外字段必须真实存在，不用 OHLCV 估算替代。TA-Lib ACOS/ASIN 要求输入在 [-1,1]。TA-Lib 和自建因子原始字段的最新值无效时会报错，不会悄悄沿用旧值。

Qlib IMAX/IMIN 是从窗口最老一根开始的 1 基位置，相同极值取第一个，不是距极值的天数；IMXD 是两者之差。RSQR 对平盘/近似平盘遵循 Qlib 的标准差容差并视为未定义。使用旧版反向位置或平盘结果的研究、回测应在升级后重跑；不会自动重写已保存结果。

基本面：

~~~python
fundamentals = get_fundamentals(
    ["PE", "PB", "ROE", "MARKET_CAP"],
    symbols,
)
~~~

常用公开别名还包括 <code>REVENUE_GROWTH</code>、<code>DEBT_TO_EQUITY</code> 和 <code>FREE_CASH_FLOW</code>。只使用平台真实支持、按时点可见的字段，不要发明字段或读取未来财报。

美股与港股股票池支持持久化当前快照和历史季度财报导入。交易所路由股票（如 <code>Crypto:00700/HKD@gate:spot</code>）会通过底层 <code>HKStock:00700</code> 身份读取时点基本面，同时保留准确的 Gate 产品身份用于实盘下单。

多标的 <code>factor</code>/<code>indicator</code> 调用必须传 symbol；只有单标的数据门户可以省略 symbol。

---

## 12. 仓位与订单 API

读取仓位：

~~~python
position = get_position(g.symbol)
all_positions = get_positions()
~~~

Position 常用字段：

- <code>symbol</code>
- <code>amount</code>
- <code>avg_cost</code>
- <code>last_price</code>
- <code>market_value</code>
- <code>position_side</code>

显式分腿的 swap 策略（`long_only`、`short_only`、`both` 或 `neutral`）必须读取自己拥有的分腿：

~~~python
long_position = get_position(g.symbol, position_side="long")
short_position = get_position(g.symbol, position_side="short")
~~~

在显式分腿策略中，不要把 <code>get_position(symbol)</code> 当成自动合成的净仓位。<code>get_positions()</code> 可能包含 <code>symbol::long</code>、<code>symbol::short</code> 这样的分腿键。判断某条腿是否有仓时建议使用 <code>abs(position.amount)</code>。<code>one_way</code> 是特意保留的例外：即使交易所账户使用双向持仓，运行时仍会把该策略唯一的活动腿暴露为一个有符号策略持仓。

不要混淆下面几个不同层级的定义：

| 名称 | 所属层级 | 含义 |
| --- | --- | --- |
| <code>direction_mode</code> | 策略清单 | 策略被允许使用的方向能力：<code>long_only</code>、<code>short_only</code>、<code>one_way</code>、<code>both</code> 或 <code>neutral</code> |
| <code>position_side</code> | 仓位/订单 | 合约 hedge mode 中的 <code>long</code> 或 <code>short</code> 分腿；现货只有 long 库存 |
| 订单 value/target | 策略源码 | 希望增减或达到的数量、价值、权重；做空目标在源码中使用负数 |
| <code>open/add/reduce/close</code> | 运行时订单意图 | 引擎根据当前同步仓位和目标差额生成的标准动作，提交数量使用绝对值 |
| <code>execution_mode</code> | 部署 | <code>signal</code> 只发信号，<code>live</code> 才提交真实订单 |
| <code>coexistence_mode</code> | 账户仓位归属 | <code>strict</code> 或 <code>advanced</code>，决定用户仓位怎样与策略仓位共存；它不是交易方向 |

部署的 <code>execution_mode</code> 在订单入队时固定。之后把部署从 <code>signal</code> 切换到 <code>live</code>，只影响新生成的入场订单；已排队的信号订单不会升级成真实订单。模式发生变化时，运行时会拒绝不再匹配的新开仓，但允许止损、止盈和平仓等降低风险的退出继续执行。

订单函数：

| 函数 | 含义 |
| --- | --- |
| <code>order(symbol, amount)</code> | 增减指定数量 |
| <code>order_value(symbol, value)</code> | 增减指定报价币价值 |
| <code>order_target(symbol, amount)</code> | 把持仓调整到目标数量 |
| <code>order_target_value(symbol, value)</code> | 调整到目标价值 |
| <code>order_target_percent(symbol, percent)</code> | 调整到组合权益的目标比例 |

目标型 API 最适合可重复执行的再平衡逻辑。每个订单都应提供稳定的 <code>reason</code>：

~~~python
order_target_percent(
    g.symbol,
    0.5,
    reason="breakout_long_entry",
)
~~~

常用订单参数：

| 参数 | 含义 |
| --- | --- |
| <code>reason</code> | 稳定、可审计的原因 |
| <code>position_side</code> | swap 双向持仓的 <code>long</code> 或 <code>short</code> 腿 |
| <code>client_order_id</code> | 幂等与状态查询引用，最多 100 个字符 |
| <code>order_type</code> | <code>market</code> 或 <code>limit</code> |
| <code>limit_price</code> | 限价单必需的正数价格 |
| <code>execution_algo</code> | <code>market</code>、<code>limit</code> 或 <code>maker_then_market</code> |
| <code>maker_wait_sec</code> | maker 等待多久后回退为市价 |
| <code>maker_offset_bps</code> | maker 价格偏移，单位为基点 |
| <code>protection</code> | 保护参数映射；可包含本节列出的止损、止盈、追踪和时间字段 |
| <code>stop_loss_pct</code> | 相对持仓成本的固定止损小数比率 |
| <code>stop_loss_price</code> | 固定绝对止损价 |
| <code>take_profit_pct</code> | 相对持仓成本的固定止盈小数比率 |
| <code>take_profit_price</code> | 固定绝对止盈价 |
| <code>trailing_stop_pct</code> | 相对持仓后续峰值/谷值的追踪距离 |
| <code>trailing_stop_points</code> | 相对后续峰值/谷值的绝对点数追踪距离 |
| <code>trailing_activation_pct</code> | 相对持仓成本的追踪激活盈利阈值 |
| <code>trailing_activation_points</code> | 激活追踪所需的绝对有利点数 |
| <code>exit_fraction</code> | 单次退出当前持仓腿的比例，范围 <code>(0, 1]</code> |
| <code>stop_loss_exit_fraction</code> | 可选的止损专用退出比例 |
| <code>take_profit_exit_fraction</code> | 可选的止盈专用退出比例 |
| <code>trailing_exit_fraction</code> | 可选的移动止损专用退出比例 |
| <code>time_limit_exit_fraction</code> | 可选的持仓时限专用退出比例 |
| <code>time_limit_seconds</code> | 持仓最长保留秒数 |
| <code>trailing_rebase_on_scale_in</code> | 同方向加仓时是否重置追踪状态和持仓计时，默认 <code>True</code> |

<code>type</code> 和 <code>price</code> 是分别对应 <code>order_type</code> 和限价 <code>limit_price</code> 的兼容别名；新策略应使用规范名称。编译器和运行时都会拒绝表外关键字，而不是静默忽略。

使用稳定客户端引用的示例：

~~~python
def submit_entry():
    g.entry_ref = order(
        g.symbol,
        1,
        position_side="long",
        order_type="limit",
        limit_price=100.0,
        client_order_id="breakout-long-20250102",
        reason="breakout_long_entry",
    )


def monitor_entry(cancel_requested):
    status = get_order_status(g.entry_ref)
    working = ("queued", "deferred", "submitted", "open", "partial")
    if cancel_requested and status["status"] in working:
        cancel_order(g.entry_ref)
~~~

新策略中，所有需要重试、取消、对账或推进运行周期的订单都必须显式传入稳定的 <code>client_order_id</code>。订单函数会返回该 ID，供 <code>get_order_status</code> 查询。旧源码未传 ID 时仍可能返回 <code>None</code>，但这只是迁移行为，不是新策略契约。

常见活动状态包括 <code>unknown</code>、<code>queued</code>、<code>deferred</code>、<code>submitted</code>、<code>open</code> 和 <code>partial</code>；终态包括 <code>filled</code>、<code>rejected</code>、<code>failed</code>、<code>cancelled</code>/<code>canceled</code> 和 <code>expired</code>。<code>partial</code> 不是完全成交，不能按计划数量推进状态。订单终态和交易所仓位同步可能短暂错开，因此复用资金、开始新周期或反向开仓前，必须同时确认订单终态和同步仓位。实盘撤单也是异步过程。<code>consume_last_exit_reason(symbol)</code> 会返回并清除最近一次保护离场原因。

现货和所有非 Crypto 市场当前按 long-only 编写。多头离场条件与空头入场条件必须独立；不要把 <code>target=0</code> 的离场自动改成负仓位。

引擎会处理手续费、滑点、最小交易单位、成交量上限、涨跌停和停牌。被延迟或拒绝的订单会出现在订单审计账本中，不应从“没有成交”直接推断策略没有发单。

实盘中，同一持仓腿存在活动订单时会抑制重复请求，直到订单对账完成。目标仓位跨越零点时采用“先平后开”：先平掉当前腿，等待成交和仓位同步确认，再开反向腿。策略状态必须根据确认后的订单状态或同步仓位推进，不能仅因为调用了订单函数就假定成交。

---

## 13. 止损、止盈、追踪和时间保护

保护参数可以传给全部五个订单函数，但应随开仓或同方向加仓声明。最直接的写法是把字段作为订单关键字传入：

~~~python
order_target_percent(
    g.symbol,
    0.8,
    reason="breakout_long_entry",
    stop_loss_pct=0.03,
    take_profit_pct=0.08,
    trailing_stop_pct=0.025,
    trailing_activation_pct=0.02,
    time_limit_seconds=86400 * 10,
)
~~~

Protection V2 还支持绝对价格、点数移动止损和单次部分退出：

~~~python
order_target_percent(
    g.symbol,
    0.8,
    reason="absolute_protected_entry",
    stop_loss_price=96.0,
    take_profit_price=112.0,
    trailing_stop_points=2.5,
    trailing_activation_points=4.0,
    exit_fraction=0.5,
    stop_loss_exit_fraction=1.0,
)
~~~

也可以使用一个字面量映射；同一次调用中的内联字段会覆盖映射中的同名字段：

~~~python
order_target_percent(
    g.symbol,
    0.8,
    reason="breakout_long_entry",
    protection={
        "stop_loss_pct": 0.03,
        "take_profit_pct": 0.08,
    },
    trailing_stop_pct=0.025,
    trailing_activation_pct=0.02,
)
~~~

或在可执行处理器/定时回调中、下单之前设置后续开仓的默认保护（不要在 <code>initialize</code> 中调用；清单发现阶段不会保留运行时保护状态）：

~~~python
set_default_protection(
    stop_loss_pct=0.03,
    take_profit_pct=0.08,
)
~~~

<code>set_default_protection</code> 会作用于之后没有有效逐单保护的订单；逐单保护优先。需要清除默认值时调用 <code>set_default_protection()</code>。Crypto swap 策略如果声明需要保护，建议在每个开仓腿的订单上直接传入有效保护；AI 验证不会只凭默认保护推断每条开仓腿都已受保护。

参数契约：

| 参数 | 单位和范围 | 行为 |
| --- | --- | --- |
| <code>stop_loss_pct</code> | 小数比率，<code>0..1</code> | 多头触发价为成本价 × <code>(1-pct)</code>，空头为成本价 × <code>(1+pct)</code> |
| <code>stop_loss_price</code> | 正数绝对价格 | 多头必须低于入场成本，空头必须高于入场成本 |
| <code>take_profit_pct</code> | 小数比率，<code>0..5</code> | 多头触发价为成本价 × <code>(1+pct)</code>，空头为成本价 × <code>(1-pct)</code> |
| <code>take_profit_price</code> | 正数绝对价格 | 多头必须高于入场成本，空头必须低于入场成本 |
| <code>trailing_stop_pct</code> | 小数比率，<code>0..1</code> | 激活后，多头跟随最高价、空头跟随最低价 |
| <code>trailing_stop_points</code> | 非负绝对点数 | 激活后，按该价格距离跟随有利峰值/谷值 |
| <code>trailing_activation_pct</code> | 小数比率，<code>0..5</code> | 从成本价开始计算的盈利激活阈值；只有它而没有追踪距离不会产生保护 |
| <code>trailing_activation_points</code> | 非负绝对点数 | 从入场价开始计算的有利移动激活阈值 |
| <code>exit_fraction</code> | 小数比例，<code>(0, 1]</code> | 单次退出当前持仓腿的该比例；<code>1</code> 表示全部退出 |
| <code>stop_loss_exit_fraction</code> | 小数比例，<code>(0, 1]</code> | 可选止损覆盖值；未设置时继承 <code>exit_fraction</code> |
| <code>take_profit_exit_fraction</code> | 小数比例，<code>(0, 1]</code> | 可选止盈覆盖值；未设置时继承 <code>exit_fraction</code> |
| <code>trailing_exit_fraction</code> | 小数比例，<code>(0, 1]</code> | 可选移动止损覆盖值；未设置时继承 <code>exit_fraction</code> |
| <code>time_limit_exit_fraction</code> | 小数比例，<code>(0, 1]</code> | 可选持仓时限覆盖值；未设置时继承 <code>exit_fraction</code> |
| <code>time_limit_seconds</code> | 非负整数秒 | 达到持仓时限后退出；<code>0</code> 表示关闭 |
| <code>trailing_rebase_on_scale_in</code> | 布尔值，默认 <code>True</code> | <code>True</code> 在同方向加仓时重置追踪峰谷、激活状态和持仓计时；<code>False</code> 保留已经激活的追踪状态和原计时 |

所有 pct 都是小数比率：<code>0.03</code> 表示 3%，不是 0.03% 或 3。<code>0</code> 会关闭相应规则。运行时会把负值归零并把过大值限制到上表范围，但策略源码和 AI 生成结果不应依赖这种纠正；应直接提供范围内的值。

字段名必须精确。Strategy API V2 接受 <code>stop_loss_price</code> 和 <code>take_profit_price</code>，但不接受含义不清的 <code>stop_loss</code>、<code>take_profit</code> 或 <code>stop_price</code> 别名。绝对价格/点数字段与对应 pct 字段同时存在时，绝对字段优先。方向不合法的绝对价不会触发；如果创建订单时还不知道入场价，应同时提供合法的 pct 回退值。

部分保护采用保守的“一次触发”语义。订单成交到目标剩余仓位后，已触发的规则会解除，连续价格 Tick 不会反复减仓；同一保护中的其他止损、止盈、移动止损或时间规则仍保持有效。需要重新启用已触发规则时，应在新的开仓或同方向仓位更新中显式附加。实盘会把待完成的目标仓位和触发原因写入会话快照，重启后不会重复提交同一笔部分退出。

触发原因专属的退出比例为 <code>0</code> 时继承 <code>exit_fraction</code>；共享退出比例本身必须大于零。非法或非有限的比例会被拒绝，不会自动变成全仓退出。

实盘部分退出会跨重启保存订单引用和起始仓位。交易所数量步长导致可执行数量取整时，运行时须同时确认订单已全部成交、对应持仓账本已更新，才解除该持仓腿的等待状态。拒单或撤单后重试仍沿用最初的剩余仓位目标，不会对已减少的持仓再次套用退出比例。全仓退出仍须确认仓位归零。

部分退出和点数追踪由运行时执行，依赖策略工作进程和新鲜行情；服务中断时，这些规则不会在交易所继续执行。原生订单适配器会跳过无法准确表达的规则，不会擅自改变退出数量或追踪含义。独立配置的全仓止损/止盈仍可在支持的交易所挂原生保护单，股票券商的原生保护仍需显式开启。原生单与运行时采用相同的绝对价格优先级。回测中的延迟保护订单保留最初的目标剩余仓位，每个仓位在每根 K 线只尝试一次，并只记录一次触发事件。

<code># @param stop_loss_pct ...</code> 只会声明运行面板参数，不会自动启用止损。处理器必须读取它并传给开仓订单：

~~~python
def handle_data(context, data):
    stop_loss_pct = float(context.params.get("stop_loss_pct", 0.03))
    if should_enter:
        order_target_percent(
            g.symbol,
            0.5,
            reason="protected_entry",
            stop_loss_pct=stop_loss_pct,
        )
~~~

固定止损/止盈、追踪保护和信号离场是不同机制。只有订单上的有效字段或运行时默认保护会建立保护状态；参数声明、注释或普通离场条件都不能证明已经附加固定保护。保护离场后可用 <code>consume_last_exit_reason(symbol)</code> 读取并清除 <code>stop_loss</code>、<code>take_profit</code>、<code>trailing_stop</code> 或 <code>time_limit</code> 原因。

回测规则：

- 跳空越过保护价时按可成交的 bar 开盘价处理。
- bar 内触发按触发价处理。
- 同一 bar 同时触发多个保护时，默认 conservative 模式优先止损，再追踪止损、时间限制、止盈。
- 部分保护沿用相同的触发与跳空规则，只退出当前持仓腿的 <code>exit_fraction</code>，随后解除。

实盘使用独立价格时钟检查同样的保护语义，不必等待下一根策略 bar。保护状态会保存并可在会话重启后恢复。

券商股票实盘的价格保护和交易回调只在交易所常规交易时段求值，包含节假日、夏令时、提前收盘和午休规则。盘外报价不会锁定运行时止盈止损；开盘后按最新价格与持仓重新判断。尚未提交的订单不能跨收盘或午休补发，会在本地失效。券商已经接受的订单、原生保护单和提交结果未知的订单仍继续对账。本规则不改变加密货币交易。

股票实盘报价必须携带行情源的原始时间，属于当前连续交易时段，且不晚于当前时间、距当前不超过 `EQUITY_QUOTE_MAX_AGE_MINUTES`。在“系统设置 → 实盘交易 → 报价最大允许延迟（分钟）”中设置，范围为 1–60 的整数，默认 16 分钟；保存后需重启交易及策略运行 Worker。默认值允许使用 15 分钟延迟行情，但延迟价格可能导致本地止盈止损触发滞后，并与实际成交价不同。股票接收缓存使用相同有效期，命中缓存不会刷新行情源时间。缺少时间、过期或上一交易时段的报价不参与自动止盈止损和日线调仓，待有效报价恢复后重新判断。正常休市不因此标记为行情异常；回测、加密货币和仅通知模式的规则不变。

---

## 14. 杠杆和做空

只有 universe 中全部静态标的都是 Crypto swap 时，源码才能声明：

~~~python
def initialize(context):
    g.symbol = "Crypto:BTC/USDT@swap"
    context.set_universe([g.symbol])
    context.subscribe(frequency="1h")
    context.allow_leverage(max_leverage=5)
~~~

规则：

- Crypto spot、股票、指数/股票池和其他非 Crypto 市场不能调用 <code>allow_leverage</code>。
- 动态 universe 不能启用合约杠杆。
- 回测或部署选择的杠杆不能超过源码声明的最大值。
- 源码没有许可时，运行面板不能强制开启杠杆。
- 用户选择的杠杆由运行时应用，不要再在订单金额中手工乘一次。
- 做空只应出现在 swap 策略中，并且必须有独立的空头入场、空头离场和风险规则。

### 交易方向能力

新的 Crypto swap 策略应在 `initialize` 中声明方向能力：

~~~python
context.set_metadata(direction_mode="one_way")
~~~

支持 `long_only`（仅做多）、`short_only`（仅做空）、`one_way`（一个策略持仓在多空之间切换）、`both`（独立多空腿）和 `neutral`（中性双腿）。`one_way` 会自动适配交易所单向持仓账户，或在双向持仓账户中只操作一条活动腿；`both` 和 `neutral` 仍要求双向持仓模式。这个声明不会下单，也不会覆盖策略信号。

新建 Crypto swap 策略必须显式声明 <code>direction_mode</code>。<code>one_way</code> 使用 <code>get_position(symbol)</code> 读取有符号净持仓，订单省略 <code>position_side</code>，反转时先平当前方向，等同步为空仓后再开反向。分腿模式则在每次合约仓位读取和订单调用中显式传入 <code>position_side</code>。编译器对旧源码的推断只用于迁移。现货策略按 <code>long_only</code> 编写。

### 双向持仓示例

下面示例持续保留一张多头核心仓，并在价格跌破均线时独立开启一张空头对冲仓：

~~~python
"""BTC Long Core With Short Hedge
Maintains independent long and short swap legs in exchange hedge mode.
"""


def initialize(context):
    g.symbol = "Crypto:BTC/USDT@swap"
    context.set_universe([g.symbol])
    context.subscribe(frequency="1h")
    context.set_warmup(60)
    context.allow_leverage(max_leverage=5)
    context.set_metadata(direction_mode="both")


def handle_data(context, data):
    bars = get_history(51, "1h", "close", g.symbol)
    if len(bars) < 51:
        return

    price = float(bars["close"].iloc[-1])
    average = float(bars["close"].tail(50).mean())
    long_position = get_position(g.symbol, position_side="long")
    short_position = get_position(g.symbol, position_side="short")

    if abs(float(long_position.amount or 0.0)) < 0.5:
        order_target(
            g.symbol,
            1,
            position_side="long",
            reason="core_long",
        )

    hedge_required = price < average
    if hedge_required and abs(float(short_position.amount or 0.0)) < 0.5:
        order_target(
            g.symbol,
            -1,
            position_side="short",
            reason="open_short_hedge",
        )
    elif not hedge_required and abs(float(short_position.amount or 0.0)) >= 0.5:
        order_target(
            g.symbol,
            0,
            position_side="short",
            reason="close_short_hedge",
        )
~~~

数量单位取决于交易所合约规格，不能假定一张合约一定等于一个基础币。实盘启动前，平台会确认账户持仓模式。<code>one_way</code> 可以运行在两种账户模式上：双向持仓账户中，运行时会显式路由当前多头或空头腿，并继续强制先平后反转。<code>both</code> 和 <code>neutral</code> 只有确认处于 hedge mode 才能启动。运行中的 <code>one_way</code> 策略会占用账户/交易所/市场/标的的完整策略归属；重复占用返回 <code>strategyV2.liveLegConflict</code>。

不要只用 <code>g.long_qty</code>/<code>g.short_qty</code> 维护权威仓位。订单可能被拒绝、延迟、部分成交或按交易所规则取整。推进策略周期前必须读取同步后的分腿仓位和订单状态。

---

## 15. 完整 CTA 教程：双 EMA 趋势策略

~~~python
"""Dual EMA Long Trend
Trades a long-only daily SPY trend with a protected entry and next-open fills.
"""

# @param fast_period int 20 Fast EMA period range=5:80:5
# @param slow_period int 50 Slow EMA period range=20:250:10
# @param target_pct float 0.95 Target portfolio weight range=0.1:1.0:0.05
# @param stop_loss_pct float 0.05 Entry stop-loss ratio range=0.01:0.15:0.01


def initialize(context):
    g.symbol = "USStock:SPY"
    context.set_universe([g.symbol])
    context.subscribe(frequency="1d")
    context.set_warmup(300)
    context.set_benchmark("USStock:SPY")


def handle_data(context, data):
    fast_period = int(context.params.get("fast_period", 20))
    slow_period = int(context.params.get("slow_period", 50))
    target_pct = float(context.params.get("target_pct", 0.95))
    stop_loss_pct = float(context.params.get("stop_loss_pct", 0.05))

    if fast_period >= slow_period:
        log.warning("fast_period must be smaller than slow_period")
        return

    bars = get_history(
        slow_period + 2,
        "1d",
        "close",
        g.symbol,
    )
    if len(bars) < slow_period + 1:
        return

    close = bars["close"]
    fast_now = float(close.ewm(span=fast_period, adjust=False).mean().iloc[-1])
    slow_now = float(close.ewm(span=slow_period, adjust=False).mean().iloc[-1])
    position = get_position(g.symbol)

    if fast_now > slow_now and position.amount <= 0:
        order_target_percent(
            g.symbol,
            target_pct,
            reason="dual_ema_long_entry",
            stop_loss_pct=stop_loss_pct,
        )
    elif fast_now < slow_now and position.amount > 0:
        order_target_percent(
            g.symbol,
            0.0,
            reason="dual_ema_long_exit",
        )
~~~

为什么这样写：

- universe、周期和 benchmark 都在源码中。
- warm-up 覆盖慢 EMA，但仍检查实际数据长度。
- 快慢周期错误时直接停止本 bar。
- 入场与离场互斥，死叉只平多，不开空。
- 读取当前已完成日线后发单，下一根开盘成交。
- 只有入场附带保护，离场目标为 0。

---

## 16. Portfolio 教程：每周因子再平衡

~~~python
"""S&P 500 Momentum Basket
Selects the strongest five point-in-time pool members and rebalances weekly.
"""

# @param holdings int 5 Number of holdings range=3:20:1
# @param max_weight float 0.18 Maximum weight per holding range=0.05:0.3:0.01


def initialize(context):
    context.set_universe(pool="sp500")
    context.subscribe(frequency="1d")
    context.set_warmup(80)
    context.set_benchmark("USStock:SPY")
    run_weekly(rebalance, weekday=1, time="09:35")


def rebalance(context, data):
    holdings = int(context.params.get("holdings", 5))
    max_weight = float(context.params.get("max_weight", 0.18))
    symbols = get_universe_stocks()
    if len(symbols) < holdings:
        return

    scores = get_factors(symbols, "momentum_20")
    if scores.empty or "momentum_20" not in scores.columns:
        return

    ranked = scores["momentum_20"].dropna().sort_values(ascending=False)
    selected = list(ranked.head(holdings).index)
    if not selected:
        return

    target_weight = min(max_weight, 0.95 / len(selected))
    current = get_positions()

    for symbol in current:
        if symbol not in selected:
            order_target_percent(symbol, 0.0, reason="weekly_remove")

    for symbol in selected:
        order_target_percent(symbol, target_weight, reason="weekly_select")
~~~

此类策略必须使用按时点解析的 universe 和因子数据。回测还要关注覆盖率、幸存者偏差、换手、交易成本、最小交易单位和无法成交订单。

---

## 17. 回测、结果和诊断

回测请求的核心字段：

~~~json
{
  "code": "...",
  "startDate": "2024-01-01",
  "endDate": "2025-12-31",
  "initialCapital": 100000,
  "commission": 0.0005,
  "slippage": 0.0005,
  "leverageEnabled": false,
  "leverage": 1,
  "params": {},
  "persist": true
}
~~~

还可以传 <code>sourceId</code> 或 <code>strategyId</code> 读取已保存源码。市场、标的和周期不能从请求覆盖。

重点检查：

- <code>resultStatus</code>：<code>no_signals</code>、<code>open_position_only</code> 或 <code>completed_trades</code>。
- <code>totalExecutions</code>：实际成交次数。
- <code>totalTrades</code>：已平仓交易次数，不等于成交次数。
- <code>rawTrades</code>/<code>executions</code>：开仓、加仓、减仓、平仓成交。
- <code>closedTrades</code>：完整往返交易。
- <code>orderLedger</code>：成交、延迟、拒绝及原因。
- <code>holdingSnapshots</code>、<code>rebalanceRecords</code>：组合过程。
- <code>equityCurve</code>、回撤、胜率、Profit Factor 和 benchmark/excess return。
- <code>dataProvenance</code> 和 <code>executionAssumptions</code>：数据来源与执行假设。

### 成本与执行假设

- 每次成交都会收取手续费。完整往返交易的已实现利润会同时扣除分摊后的开仓手续费和平仓手续费。
- 滑点按照结果中的执行假设应用。
- Strategy API V2 回测当前**不模拟 Crypto 资金费用**。应确认 <code>executionAssumptions.fundingMode == "not_modeled"</code>；杠杆 swap 回测不能不估算资金费就直接与实盘净利润比较。
- 实盘使用交易所返回的成交手续费，并在可用时同步资金费/账户账单。手续费可能以报价币、基础币或平台折扣币收取，因此换算与对账可能晚于成交。
- 应测试多组手续费和滑点假设。成本轻微上升就失去优势的策略不够稳健。

回测中心还支持因子研究。回测可按系统设置扣除积分；执行失败会自动退款。前端请求超时不等于服务端任务失败，重复提交前应先检查回测历史。

零成交不一定是系统错误：可能是数据不足、条件从未触发、参数不合理、标的无数据或订单被拒绝。先看日志和 orderLedger。

---

## 18. 部署与实盘边界

部署核心字段包括：

- <code>sourceId</code>
- <code>name</code>
- <code>initialCapital</code>
- <code>executionMode</code>：<code>signal</code> 或 <code>live</code>
- 可选 <code>credentialId</code>、<code>params</code>、杠杆、仓位方向和通知配置

部署创建后状态为 stopped，必须显式 start。删除前必须先停止。

当前 live 账户边界：

| 市场 | 支持的实盘通道 | 产品边界 |
| --- | --- | --- |
| Crypto | Binance、Bitget、Bybit、OKX、Gate、HTX | 普通 spot 与 swap 按交易所和账户能力支持 |
| 交易所直接股票 | Gate 股票通道 | <code>direct_equity / spot / stock</code>；美股和港股必须保留目录返回的准确币种，只做多 |
| 交易所代币化股票 | OKX、Bybit、Bitget Reality | OKX/Bybit 使用 <code>tokenized_equity / spot / spot</code>；Bitget 使用 <code>tokenized_equity / spot / reality</code>；必须通过目录和地区可用性校验 |
| 交易所股票永续 | Binance、OKX、Bitget、Bybit、Gate | <code>stock_perpetual / swap / swap</code>；属于衍生品，遵守 Crypto swap 方向和杠杆规则，必须使用准确原生合约 |
| Binance bStocks | Binance | <code>tokenized_equity / spot / spot</code>；必须使用目录中的准确交易对（如 <code>NVDAB/USDT</code>），按普通现货下单且不可使用杠杆 |
| 未验证交易所股票 | HTX | 在权威产品元数据和执行 API family 验证完成前拒绝 |
| USStock | Alpaca、IBKR、Tiger、Webull、方德 | 当前券商策略按 long-only |
| HKStock | Tiger、方德 | 仅做多 |
| Futures | 无 | 自动策略下单暂未开放；方德仅支持手动交易 |
| 其他可解析市场 | 暂无 | 可回测或有数据不等于支持实盘 |

混合市场 live 不支持，其他市场不能强行用不匹配的凭证部署。一个实盘资金分配还必须保持兼容的计价/结算币种和 API family；例如不能因为底层都是港股公司，就把 HKD Gate 直接股票和 USDT 股票永续放进同一资金池。

### 仓位归属、对账与账户风控

- 实盘策略只能管理分配给自己的策略仓位。用户手工持仓和其他策略拥有的仓位不能被该策略平掉。
- Crypto 现货和合约都支持高级共存。归属基线按账户凭证、市场类型、规范标的和持仓腿分别记录；现货只有 long 库存，合约按 long/short 分腿。
- 核对恒等式是：<code>账户仓位 = 策略分配仓位 + 用户保护仓位 + 未知差额</code>。允许继续开仓要求未知差额处于容差范围内。

| 归属模式 | 用户保护仓位 | 行为 |
| --- | --- | --- |
| <code>strict</code>（默认） | 固定为 0 | 账户出现未分配仓位时暂停该方向开仓/加仓，不会自动平仓 |
| <code>advanced</code> | 用户确认时记录 <code>账户仓位 - 策略仓位</code> | 策略可以与该保护基线共存；后续产生新的未知差额时仍暂停开仓/加仓 |

- 漂移只暂停同方向的新开仓和加仓，并在状态首次变化时记录一次包含账户、策略、保护和未知数量的日志；相同状态不会反复刷日志。
- 网格策略会在每次挂单同步时执行同一归属核对。发生漂移或暂时无法取得归属快照时，会撤销该持仓腿尚未成交的 entry 挂单；在账户真实状态不可用期间，已经确认的 exit、止损、止盈和 reduce-only 保护单继续保留。只有新鲜快照明确证明账户低于策略分配或保护分配时，才会撤销可能超量的 exit 挂单并重新计算安全退出数量。
- 平仓和减仓保持可用，但数量同时受策略账本、交易所实际仓位和用户保护基线约束，绝不会越过保护仓位。平仓不是修复未知差额的工具。
- “持仓归属与修复”页面提供：<code>protect_manual</code>（把当前差额设为用户保护基线并启用高级共存）、<code>strict_mode</code>（清除基线并恢复严格模式）和 <code>recheck</code>（重新拉取并核对）。这些动作只修改归属记录，不会自动开仓或平仓。
- 高级共存是 QuantDinger 的账本隔离，不是交易所物理隔离。现货同币种仍共享账户余额；合约同方向仓位仍共享交易所均价、保证金和强平风险。
- 同账户/交易所/市场/标的/持仓腿采用独占归属。确认 hedge mode 后，可以由两个 long-only、short-only 策略分别使用相反腿；<code>both</code>/<code>neutral</code> 会占用两条腿。
- 策略计算后还会应用最小数量、数量步长、最小名义金额、可用保证金、杠杆和交易所上限，最终提交数量可能与原始请求不同。
- 只有合约开仓/加仓会设置保证金模式和杠杆；平仓/减仓跳过账户配置，避免配置接口故障阻塞退出。Binance 返回 HTTP 408、<code>-1007</code> 或“execution status unknown”时，运行时会回读保证金模式/杠杆；只有回读与目标一致才继续开仓。
- 可选账户风控会按总名义敞口、预计保证金、总杠杆或单标的敞口拒绝订单。这类结果是需要调整配置或仓位的风控警告，不能绕过保护。
- 行情、私有 WebSocket 事件与定期 REST 对账共同工作。WebSocket 提供低延迟，REST 仍是断线或漏事件后的恢复来源。

先用 signal 模式验证通知、信号频率和状态恢复，再考虑 live。回测通过不代表连接、余额、最小下单量、交易所规则和网络状态一定满足实盘。

---

## 19. 安全限制和常见失败

策略运行在安全执行环境中。禁止文件、网络、数据库、进程、动态执行、反射和不安全导入。

清单发现与运行时回调分别在无凭证的独立进程中执行。一次回测只接收不可变行情快照，运行结束后进程退出；每个实盘部署拥有一个持续运行的回调进程，用于保存可序列化策略状态。隔离进程只接收行情帧、策略参数、风险设置和订单状态快照，不接收数据库连接、交易所凭证、应用密钥或下单客户端。回调结果以经过校验的订单意图返回，可信交易进程继续负责账户校验、对账、fencing 和交易所下单。

在 Linux 上，系统会在加载策略处理器前启用失败即关闭的文件系统与系统调用限制；内核隔离无法启用时，策略不会运行。回调超时会终止对应隔离进程，不会让不受信任代码继续留在 API、回测、策略评估或交易进程中。

各执行阶段有意采用不同进程边界：

| 阶段 | 进程生命周期 | 允许进入进程的数据 | 返回可信宿主的结果 |
| --- | --- | --- | --- |
| 清单发现 | 每次源码检查使用一个一次性进程 | 源码和固定发现助手 | 标的、订阅、调度、处理函数名称和元数据 |
| 回测 | 每次运行使用一个一次性进程 | 已校验源码、序列化行情、参数、成交假设和标的规则 | 报告数据、成交、日志和可序列化状态 |
| 实盘回调 | 每个运行中部署使用一个持久进程 | 增量行情、参数、风险设置、策略自有仓位和订单状态快照 | 经校验的订单意图、日志和可序列化状态 |

沙箱不是下单网关。它不能建立交易所会话、查询数据库、解密凭证或直接提交订单。订单意图到达交易所前，交易工作进程仍会独立执行归属、余额、标的、账户模式、对账、风控、租约和 fencing 校验。

只有可序列化的策略状态能够持久化。需要跨重启保存的状态应使用 <code>g</code> 和 <code>PERSIST_RUNTIME_STATE</code>。文件、Socket、线程、数据库对象、导入进程状态以及不能通过 JSON 传输边界的对象都不受支持。沙箱超时、协议失败或内核隔离失败都属于执行失败；QuantDinger 不会降级为在可信应用进程内运行回调。

官方部署默认值如下：

| 配置项 | 默认值 | 作用 |
| --- | ---: | --- |
| <code>STRATEGY_RUNTIME_SANDBOX_TIMEOUT_SECONDS</code> | <code>120</code> | 完整实盘沙箱请求的超时，限制在 2–300 秒 |
| <code>STRATEGY_RUNTIME_SANDBOX_MEMORY_MB</code> | <code>2048</code> | 实盘回调进程地址空间上限 |
| <code>STRATEGY_BACKTEST_SANDBOX_TIMEOUT_SECONDS</code> | <code>900</code> | 完整隔离回测超时 |
| <code>STRATEGY_BACKTEST_SANDBOX_MEMORY_MB</code> | <code>4096</code> | 隔离回测地址空间上限 |

实盘请求预算包含行情数据解码、运行环境准备、本次请求触发的所有回调及响应生成。行情拉取由可信宿主在请求之前完成。该预算不是每个标的或每个回调分别拥有的时间。旧配置 <code>STRATEGY_SCRIPT_CALLBACK_TIMEOUT_SEC</code> 已停用，不再参与计算。新配置缺失、为空、非数字或非有限值时使用默认 120 秒。分布式求值和启动等待至少使用沙箱预算再加 30 秒，避免外层等待提前截断沙箱请求。

超时或沙箱进程终止后，部署会停止并保留首次失败原因和操作名称，不再重试已退出的进程，也不会重放执行到一半的回调。重新启动需要创建新会话并完成正常的状态与持仓对账。增加预算不会关闭隔离或超时保护；大型组合应在部署主机上测量耗时后再调整。

不受信任策略执行应使用官方 Linux 部署。当前运行时要求支持 seccomp 和 Landlock 的 <code>x86_64</code> 或 <code>aarch64</code> Linux 内核。Windows 或 macOS 原生开发仍可使用 UI 和其他服务，但不能绕过失败关闭的沙箱错误，也不能重新启用进程内执行。运营者不得向沙箱进程添加密钥环境变量、凭证文件、宿主机 Socket 或宽泛的应用目录挂载。

以下完整标识符属于沙箱保留能力，不能被调用、作为值引用、作为回调传递，也不要复用为策略变量名或函数名：<code>eval</code>、<code>exec</code>、<code>compile</code>、<code>__import__</code>、<code>getattr</code>、<code>setattr</code>、<code>delattr</code>、<code>globals</code>、<code>vars</code>、<code>dir</code>、<code>breakpoint</code>、<code>open</code>、<code>input</code>、<code>exit</code>、<code>quit</code>、<code>chr</code> 和 <code>format</code>。校验按完整标识符匹配，不按子字符串匹配；<code>open_long</code>、<code>open_position</code>、<code>format_signal</code>、<code>dir_value</code> 等描述性名称仍然合法。

不要访问 dunder 属性，也不要通过字面量、变量、字符串拼接、字符串乘法或 f-string 动态构造 dunder 名称。即使间接构造的结果最终才解析为受限 dunder，也会被拒绝。

允许导入的根模块包括 <code>numpy</code>、<code>pandas</code>、<code>math</code>、<code>json</code>、<code>datetime</code>、<code>time</code>、<code>collections</code>、<code>functools</code>、<code>itertools</code>、<code>statistics</code>、<code>decimal</code>、<code>fractions</code> 和 <code>copy</code>。即使模块允许导入，pandas <code>read_*</code>/<code>to_*</code>、NumPy 文件加载/保存、类似 pickle 的反序列化以及字符串表达式执行方法仍会被禁止。

常见编译错误：

| 错误 | 含义 | 修复 |
| --- | --- | --- |
| <code>strategyV2.codeRequired</code> | 源码为空 | 提交完整源码 |
| <code>strategyV2.initializeRequired</code> | 缺少 initialize | 添加初始化函数 |
| <code>strategyV2.initializeFailed:...</code> | 初始化执行失败 | 只在 initialize 做声明和状态初始化 |
| <code>strategyV2.universeRequired</code> | 未声明 universe | 调用 <code>set_universe</code> |
| <code>strategyV2.handlerRequired</code> | 没有可执行处理器/定时任务 | 添加 handler 或 schedule |
| <code>strategyV2.leverageCryptoSwapOnly</code> | 杠杆市场不合法 | 仅用于静态 Crypto swap |
| <code>strategyV2.leverageNotAllowed</code> | 面板开了源码未许可的杠杆 | 源码合法许可或关闭杠杆 |
| <code>strategyV2.leverageExceedsStrategyLimit</code> | 请求杠杆超过上限 | 降低请求值 |
| <code>strategyV2.dataUnavailable:...</code> | 标的没有可用数据 | 检查规范标的和数据范围 |
| <code>strategyV2.frequencyUnsupported:...</code> | 声明了运行时不支持的周期 | 改用第 6 节列出的原生周期 |
| <code>strategyV2.tooManyFrequencies:8</code> | 策略声明超过 8 个周期 | 删除非必需订阅 |
| <code>strategyV2.frequencyNotSubscribed:...</code> | 代码读取了未订阅周期 | 在 <code>initialize</code> 中声明该周期或修正调用 |
| <code>strategyV2.noMarketData</code> | 实盘周期没有可用行情帧 | 检查标的、数据源、连接和订阅周期 |
| <code>strategyV2.initializeParamsUnavailable</code> | 在清单发现阶段读取参数 | 把读取移到处理器 |
| <code>strategyV2.directionModeViolation:...</code> | 开仓方向超出声明能力 | 修正 metadata 或信号方向；平仓仍允许 |
| <code>strategyV2.dualDirectionHedgeModeRequired:...</code> | 账户没有开启双向持仓 | 在交易所开启 hedge/双向持仓模式 |
| <code>strategyV2.hedgeModeUnknown:...</code> | 无法确认账户持仓模式 | 修复凭证/API 权限后重试 |
| <code>strategyV2.liveLegConflict:...</code> | 另一实盘策略已占用该腿 | 停止或调整冲突策略 |
| <code>position_drift_detected:...</code> | 账户、策略和保护基线存在未知差额 | 在“持仓归属与修复”中重新核对、保护用户仓位或恢复严格模式；不要绕过 |
| <code>unallocated_account_position</code> | 账户仓位高于策略仓位与保护基线之和 | 核对后将差额登记为用户保护仓位，或手工恢复一致 |
| <code>account_below_protected_allocation</code> | 账户仓位低于策略仓位与保护基线之和 | 停止新增订单并核对交易所、策略账本和保护基线 |
| 数量无效/低于最小名义金额 | 取整后无法提交 | 增加资金/权重或更换合适标的 |
| 账户风控拒绝 | 超出账户配置的敞口上限 | 降低仓位/杠杆，或有意调整限制 |
| <code>strategyV2.runtimeFailed:...</code> | 回调运行异常 | 根据处理器名和原始异常修复 |

---

## 20. 系统预设与可视化机器人模板

### 系统预设策略模板

8 个 CTA 模板和 4 个组合模板均使用 <code>system_seed version=15</code>。新建策略时使用新版模板，已保存的策略保留原有代码和参数。

本版示例参考了 2025-12-17 至 2026-12-17 的回测结果调参，该区间的表现属于样本内结果。请换一个区间并计入手续费和滑点再评估。策略可能亏损，也可能没有成交。

- CTA 默认目标仓位为账户权益的 50% 至 75%。BTC 双均线使用 4 小时线，MACD + KDJ 使用日线。两套 A 股示例使用平安银行（<code>000001.SZ</code>），回测前请确认目标金额按当时价格能买入至少一手。
- 4 个组合每周从固定的 10 只美股中选股，默认单只股票的目标权重上限为 15%。保留的持仓若调整量不足一股则跳过，移出名单的持仓仍会清仓。基本面策略依赖决策当时已披露的数据。

系统预设必须满足：

- 每个模板显式声明 <code>direction_mode</code>。<code>one_way</code> 模板使用不带 <code>position_side</code> 的有符号策略持仓，由运行时适配账户模式；显式分腿模板直接读取和操作各自分腿。
- 单向持仓趋势模板先平当前反向仓位，等待成交与空仓同步后，再开目标方向。
- 可从交易所仓位恢复的状态应以同步后的 <code>amount</code>、<code>avg_cost</code> 和订单状态为准；无法可靠重建的状态必须启用 <code>PERSIST_RUNTIME_STATE</code>。
- 每次目录更新都必须通过参数契约、编译、方向能力和合成回测测试。复制模板后如果修改了市场、方向或周期，应重新验证 manifest，而不是继续依赖模板身份。

### 可视化机器人模板

机器人模板会生成可编辑的 Strategy API V2 源码。真正可部署的契约是生成后的源码，不是右侧预览；每次手工修改后都必须重新验证。

网格、定投、马丁与分仓马丁当前生成第 7 版模板。启动运行时，如果第 6 版定投或马丁的回调函数仍与系统模板一致，执行器会在内存中升级这些函数。已保存的源码和自定义回调保持原样。要对比新旧回测结果，请用相同参数重新生成第 7 版模板。

| 模板 | 触发与资金分配 | 当前边界 |
| --- | --- | --- |
| 网格 | 将区间划分为等差/等比网格，每个入场成交后挂出对应格子的离场 | 实盘使用交易所限价挂单，回测按 OHLC 触碰重放 |
| DCA | 按固定经过分钟数、固定资金比例持续买入 | 仅 Crypto spot、仅做多 |
| 马丁 | 价格向不利方向触发层级，并逐层提高分配 | 必须限制层数、总预算和周期风险 |
| 分仓马丁 | 将马丁层级组织成多个资金分组 | 除总上限外还要限制每组 |

网格规则：

- 每个网格格子都有完整生命周期：等待入场 → 入场挂单/成交 → 对应离场挂单/成交 → 下一周期。不能实现成“逐格买入，最后一次性全部卖出”。
- <code>max_open_orders</code> 控制同时激活的入场单数量，稳定的 <code>client_order_id</code> 用于避免重复挂单。
- 实盘网格使用交易所限价单并根据成交通知对账；回测依据 bar 的 high/low 判断触碰。当一根 bar 同时跨越多格时，回测无法知道准确盘中路径，应使用足够细的周期。
- 中性网格要求 swap hedge mode 并占用多空两条腿；现货网格只能做多。

DCA 规则：

- 定投间隔按实际经过的分钟数计算，不是“K 线根数”。处理器只能在订阅 bar 到达时执行，因此间隔小于源码周期时，实际会在下一根可用 bar 执行。
- 每次投入同时受单次比例和周期总预算限制。即使启用了价格过滤、止盈、硬止损或追踪保护，也仍需设置最大定投次数。
- 部分成交的订单先等待最终结果。只要有实际成交，即使剩余部分撤单或过期，也计作一次定投，按成交金额和手续费扣减周期预算。完全未成交的拒单不占次数和预算。
- 平仓单待确认期间不会重复提交。定投定时检查触发的平仓单如果被拒且仍有持仓，会在下一根可处理的 K 线上使用新订单编号重试。
- DCA 生成源码开启 <code>PERSIST_RUNTIME_STATE</code>。退出后只有在账户仓位确认归零且存在明确离场原因时才能重置周期；不能因为仓位同步暂时落后就重复开始新周期。

马丁规则：

- 每一层都需要价格触发、计划分配、最大尝试次数、稳定客户端引用和确认成交后的状态迁移。
- 系统生成的马丁与分仓马丁源码会开启 <code>PERSIST_RUNTIME_STATE</code>。手工编辑时应保留恢复和最后一笔剩余预算的处理逻辑。
- 实盘按当前交易所和品种的实时价格判断开仓与加仓。现货保护按策略持仓匹配，合约保护分别匹配多仓和空仓。保护性平仓待确认期间暂停开仓与加仓。
- 一次跨过多个价位时可以合并下单。部分成交后撤单，重试时会扣除已成交金额和手续费。最后一层的下单金额受扣费后剩余预算限制。
- 被拒绝或部分成交的订单不能按完整成交推进层级。重启后，继续加层或平仓前必须用策略归属仓位完成状态对账。
- 马丁属于尾部风险很高的资金管理方式，必须限制总投入、层数、杠杆、止损和止损后是否重新开始。

---

## 回测回撤与资不抵债口径

- 总收益比较期末权益与初始资金；回撤比较当前权益与此前最高权益，并将初始资金纳入起点。例如净值 100 → 135.68 → 94.52，对应总收益约 -5.48%，最大回撤约 -30.34%。
- Strategy API V2 用负百分数表示回撤。汇总指标和逐点回撤基于完整记录的权益曲线计算；历史压缩保留最大回撤的峰谷、权益极值，以及首次非正权益点和前一个点。
- 资不抵债处理采用简化的 K 线收盘模型：收盘估值权益非正时强制平仓，通过 <code>liquidationAdjustment</code> 记录吸收的负余额，并停止后续策略下单。最终权益为零时回撤为 -100%。此模型没有实现各交易所的维持保证金档位或盘中强平价格，不能按交易所的精确强平结果解读。
- 以前保存的等距采样历史可能已经缺少关键图表点。需要重新回测，才能按新采样规则保存；系统不会自动改写已有历史结果。

## 21. 发布前检查清单

- [ ] 文件有英文 docstring，说明名称、universe、信号、调度和风控。
- [ ] <code>initialize</code> 只声明 universe、订阅、预热、benchmark、调度、杠杆许可和初始 <code>g</code>。
- [ ] 标的使用规范格式，Crypto 明确 spot/swap。
- [ ] 源码拥有标的和周期，不依赖运行面板覆盖。
- [ ] 参数默认值与代码回退值一致。
- [ ] 所有历史窗口都检查长度。
- [ ] 不使用未来行、负 shift 或居中 rolling。
- [ ] 指标和入场/加仓信号只读取已完成 K 线；实时价格没有覆盖最后一根 OHLC，且只用于保护与权益风控。
- [ ] 多头离场与空头入场独立。
- [ ] 双向持仓代码显式读取和操作 <code>position_side</code> 分腿。
- [ ] 已区分 <code>direction_mode</code>、<code>position_side</code>、<code>execution_mode</code> 与账户 <code>coexistence_mode</code>。
- [ ] 仓位有明确上限；网格、DCA、马丁和加仓层数有硬限制。
- [ ] 订单都有可审计 reason。
- [ ] 可重试/活动订单使用稳定客户端 ID，并且确认前不推进状态。
- [ ] 风险百分比使用小数比率。
- [ ] 只对 Crypto swap 声明杠杆，且不重复乘杠杆。
- [ ] 已明确调度时区和跨重启状态要求。
- [ ] 已验证 manifest。
- [ ] 已检查 orderLedger，而不只看收益曲线。
- [ ] 已计入开仓和平仓手续费，并在当前回测之外单独评估 swap 资金费。
- [ ] 已用不同时间区间和成本假设做稳健性测试。
- [ ] 已有至少一次成功回测后再发布。
- [ ] live 前先确认凭证、市场、余额、最小交易单位和通知。
- [ ] 复用已有现货或合约仓位时，已在持仓修复页面确认严格/高级共存模式及用户保护基线。
