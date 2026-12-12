# 添加或测试因子

[任务索引](README_CN.md) · [English](factor.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 为三周期动量增加回归测试，修改窗口以外的收盘价后结果应保持不变。使用合成价格，测试通过就保留原业务代码。

1. 阅读[因子注册表](../../backend_api_python/app/services/factors/registry.py)和[因子测试](../../backend_api_python/tests/test_factor_registry.py)。先输入 `[1, 100, 101, 102, 110]`，再仅将 `1` 替换为 `999`。两次结果都应约为 `0.10`。
2. 新增内置因子时定义稳定 ID、输入字段、参数范围、方向和预热长度。检查[统一目录](../../backend_api_python/app/services/factors/catalog.py)，避免与第三方因子重名。
3. 覆盖刚好完成预热、少一根 K 线、字段缺失和多标的面板。基本面数据仅使用当时已经发布的记录。

```sh
python scripts/contribute.py factor --check
```

提供手算结果和回归用例。若窗口结果异常，检查 N 个收益区间是否需要 N+1 个价格。
