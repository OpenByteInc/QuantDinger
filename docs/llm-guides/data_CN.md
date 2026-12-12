# 接入行情数据源

[任务索引](README_CN.md) · [English](data.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 构造两个交易场所使用同名标的的样例，只有一个场所有新报价，验证另一个场所不会复用它。

1. 独立行情插件按[接入契约](../architecture/CORE_SERVICES_CN.md)注册 `quantdinger.market_data` 入口，为每个 `FeedRoute` 返回适配器。按[核心服务测试](../../backend_api_python/tests/test_core_services.py)模拟插件发现。
2. 内置源从 [DataSourceFactory](../../backend_api_python/app/data_sources/factory.py) 接入。`get_ticker` 事件时间使用毫秒，`get_kline` 开盘时间使用秒。保留交易时段边界和缺失数据。
3. 缓存区分供应商、交易场所、产品、标的和周期。测试过期报价、部分批量结果和超时，禁止展示行情覆盖下单场所的定价。

```sh
python scripts/contribute.py data --check
```

提交标准化报价、K 线和一次失败查询。遇到价格串用时，先检查路由与缓存键，再考虑调整回退行为。
