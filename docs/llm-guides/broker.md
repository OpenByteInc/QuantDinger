# Extend a broker adapter

[All tasks](README.md) · [简体中文](broker_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Add a fake-client regression for a Tiger position with zero available shares. Check the normalized position and confirm no order is sent.

1. Start in [the broker package](../../backend_api_python/app/services/openapi_brokers/) and [its fake clients](../../backend_api_python/tests/test_openapi_brokers.py). Trace one payload through `tiger.py` or `webull.py`. `clients.py` re-exports compatibility names.
2. For a new venue, first agree on a scoped issue. Start with one read-only operation, explicit market and currency, instrument identity, quantity units and provider error mapping. Preserve account ownership. Reject unsupported capabilities.
3. For a separately approved execution change, follow [live safety](../trading/LIVE_TRADING_SAFETY.md). Test partial fills, unknown submissions and duplicate callbacks with fakes. Keep submission and reconciliation with the trading worker.

```sh
python scripts/contribute.py broker --check
```

Show the synthetic input, normalized output and fake call count. A missing position and zero available shares need distinct assertions. State which operations remain unimplemented.
