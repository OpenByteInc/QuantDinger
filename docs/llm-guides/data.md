# Connect a market data provider

[All tasks](README.md) · [简体中文](data_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Add a fixture where two venues share a symbol but only one has a fresh quote. Verify the second venue never reuses it.

1. For a separately installed feed follow [the provider contract](../architecture/CORE_SERVICES.md). Register a `quantdinger.market_data` entry point returning an adapter for one `FeedRoute`. Mock discovery as in [the core service tests](../../backend_api_python/tests/test_core_services.py).
2. For a built-in source follow [DataSourceFactory](../../backend_api_python/app/data_sources/factory.py). Normalize `get_ticker` event times in milliseconds and `get_kline` open times in seconds. Preserve session boundaries and missing bars.
3. Keep provider, venue, product, instrument and timeframe distinct. Test an expired tick, a partial batch and a provider timeout. Display data must never override execution-venue sizing.

```sh
python scripts/contribute.py data --check
```

Show one normalized quote and candle plus the failed lookup. If the wrong price appears, inspect the route and cache key before changing fallback behavior.
