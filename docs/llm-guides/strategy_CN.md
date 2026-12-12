# 贡献 Strategy API V2 策略

[任务索引](README_CN.md) · [English](strategy.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 实现一个只做多的通道突破示例，通道只使用此前已收盘的 K 线。说明跳空和历史数据不足时的信号表现。

1. 阅读[公共库要求](../../library/README.md)、[策略开发指南](../trading/STRATEGY_DEV_GUIDE_CN.md)和[实盘安全规范](../trading/LIVE_TRADING_SAFETY_CN.md)。在 `library/strategies/` 提交独立的原创文件，保留自己的私有策略。
2. 参考[现有策略](../../library/strategies/001_quantdinger_bollinger_breakout.py) 声明 `initialize`、标的池、周期、预热、元数据和 `handle_data`。按要求指定产品和交易场所。通过策略意图表达交易，不能直接导入券商客户端。
3. 将下面的示例换成自己的路径。工具调用 [inspect_strategy_v2](../../backend_api_python/app/services/strategy_v2/contract.py) 隔离解析策略，核对回调与预热长度。

```sh
python scripts/contribute.py strategy --check --file library/strategies/001_quantdinger_bollinger_breakout.py
```

解析失败时修复对应的契约错误。另附回测证据，说明市场、日期、周期、参数、手续费、滑点和撮合假设。不要为测试启动实盘。
