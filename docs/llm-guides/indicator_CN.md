# 贡献图表指标

[任务索引](README_CN.md) · [English](indicator.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 实现一个可设置周期的滚动区间中点指标。预热期留空，测试价格不变的情况，仅用于图表。

1. 先看[公共库要求](../../library/README.md)和[指标契约](../trading/INDICATOR_DEV_GUIDE_CN.md)。在 `library/indicators/` 新增独立且名称唯一的 Python 文件，标签和参数描述使用英文。
2. 参考 [Adaptive SuperTrend](../../library/indicators/001_quantdinger_adaptive_supertrend.py) 使用 `df.copy()`、参数声明和 `output`。曲线与标记逐根对齐输入 K 线，图表标记不能触发下单。
3. 将下面的示例路径换成自己的文件。工具会用模拟数据调用[平台校验器](../../backend_api_python/app/services/indicator_validation.py)。阅读提示，另测短历史和恒定价格。

```sh
python scripts/contribute.py indicator --check --file library/indicators/001_quantdinger_adaptive_supertrend.py
```

成功后会输出图形和信号序列数量。失败时检查序列长度和预热值。PR 还需提供脱敏的图表预览证据和参数。
