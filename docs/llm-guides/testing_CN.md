# 使用模拟环境测试集成

[任务索引](README_CN.md) · [English](testing.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 为非法委托数量增加回归测试，断言返回结构化错误且模拟券商调用次数为零。

1. 参考[委托校验](../../backend_api_python/tests/test_broker_order_validation.py)模拟客户端，或参考[行情异常](../../backend_api_python/tests/test_market_data_failure_contract.py)模拟数据中断。使用无密钥的独立测试副本。
2. 在依赖使用处替换对象。固定时间、标的、租户和产品，在内存中捕获调用次数和参数。读操作覆盖数据缺失、过期和恢复。
3. 写操作被拒绝时断言没有副作用。提交结果不确定时，用原始客户端订单 ID 模拟核对，超时本身不能作为重复下单的依据。

```sh
python scripts/contribute.py testing --check
```

交代输入、预期、实际结果及副作用。出现真实客户端时先停止并修复模拟位置。具体接入逻辑参阅券商或行情指南。
