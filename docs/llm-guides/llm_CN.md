# 接入模型供应商

[任务索引](README_CN.md) · [English](llm.md)

在已完成[开发环境配置](README_CN.md)的仓库根目录操作。可直接把下面的任务交给编程助手。

> 用模拟传输复现上游超时，确认配置的请求时限传递到模型客户端。

1. 跟踪 [LLMService](../../backend_api_python/app/services/llm.py) 和[配置加载](../../backend_api_python/app/utils/config_loader.py)。先确认现有 OpenAI 兼容路径或 LiteLLM 能否支持目标接口。
2. 范围确认后参考 [LiteLLM 测试](../../backend_api_python/tests/test_llm_litellm_provider.py) 模拟上游，保留租户配置和用量记录。写清模型 ID、可选参数和超时单位。
3. 覆盖成功、限流、超时、异常响应和脱敏。重试不得将租户密钥发往其他端点，全程只用虚拟凭证。

```sh
python scripts/contribute.py llm --check
```

记录模拟调用次数、实际传入的超时和脱敏错误。若发生意外回退，先检查供应商选择和重试分类。
