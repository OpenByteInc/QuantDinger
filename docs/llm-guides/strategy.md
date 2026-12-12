# Contribute a Strategy API V2 example

[All tasks](README.md) · [简体中文](strategy_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Build a long-only channel breakout example using previously closed bars for the channel. Demonstrate how a gap and a short history affect the signal.

1. Review [library requirements](../../library/README.md), [Strategy API V2](../trading/STRATEGY_DEV_GUIDE.md) and [execution safety](../trading/LIVE_TRADING_SAFETY.md). Use one original, self-contained file in `library/strategies/`. Keep private strategies private.
2. Follow [an existing example](../../library/strategies/001_quantdinger_bollinger_breakout.py) for `initialize`, universe, frequency, warm-up, metadata and `handle_data`. Declare product and venue where required. Use strategy intents and never import a broker client.
3. Substitute your path below. The checker uses [inspect_strategy_v2](../../backend_api_python/app/services/strategy_v2/contract.py) for isolated discovery. Compare the manifest with the declared handlers and warm-up.

```sh
python scripts/contribute.py strategy --check --file library/strategies/001_quantdinger_bollinger_breakout.py
```

If discovery fails, fix the reported contract error. Supply separate backtest evidence with market, period, frequency, parameters, fees, slippage and fill assumptions. Never launch a live strategy as a test.
