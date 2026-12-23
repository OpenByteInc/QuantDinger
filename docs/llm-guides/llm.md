# Integrate a model provider

[All tasks](README.md) · [简体中文](llm_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Reproduce an upstream timeout with a fake transport and ensure the configured request deadline reaches the model client.

1. Trace [LLMService](../../backend_api_python/app/services/llm.py) and [config loading](../../backend_api_python/app/utils/config_loader.py). Check whether an existing OpenAI-compatible or LiteLLM route already handles the endpoint.
2. For an approved addition follow [the LiteLLM fixtures](../../backend_api_python/tests/test_llm_litellm_provider.py). Mock the upstream, preserve tenant-specific configuration and metering, and document model IDs, optional settings and timeout units.
3. Exercise success, quota failure, timeout and malformed responses. Check redaction and ensure retries never send a tenant key to a different endpoint. Use dummy credentials only.

```sh
python scripts/contribute.py llm --check
```

Record the fake call count, observed timeout and sanitized error. If a fallback was unexpected, trace provider selection and retry classification before changing defaults.
