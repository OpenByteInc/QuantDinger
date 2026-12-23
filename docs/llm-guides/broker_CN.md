# 扩展券商适配器

[任务索引](README_CN.md) · [English](broker.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 为老虎证券可用股数为零的持仓增加模拟回归测试，检查标准化结果并确认没有下单。

1. 从[券商模块](../../backend_api_python/app/services/openapi_brokers/)和[模拟客户端](../../backend_api_python/tests/test_openapi_brokers.py)入手，沿 `tiger.py` 或 `webull.py` 跟踪一笔响应。`clients.py` 只保留兼容导出。
2. 新增券商先确认议题范围，从一个只读操作开始。明确市场、币种、标的身份、数量单位和错误映射。保留账户归属校验，拒绝未支持的操作。
3. 涉及执行逻辑时，按已确认的范围和[实盘安全规范](../trading/LIVE_TRADING_SAFETY_CN.md)，模拟部分成交、提交结果未知和重复回报。订单提交与核对仍由交易进程负责。

```sh
python scripts/contribute.py broker --check
```

附上合成输入、标准化结果和模拟调用次数。分别断言无持仓和可用数量为零，并说明尚未支持的操作。
