# Contribute a chart indicator

[All tasks](README.md) · [简体中文](indicator_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Build a chart-only rolling midpoint indicator with a configurable period. Leave the warm-up region empty and test a flat series.

1. Review the [library rules](../../library/README.md) and [indicator contract](../trading/INDICATOR_DEV_GUIDE.md). Add a uniquely named self-contained Python file in `library/indicators/` with English labels and parameter descriptions.
2. Use `df.copy()`, the parameter declarations and the `output` shape in [Adaptive SuperTrend](../../library/indicators/001_quantdinger_adaptive_supertrend.py). Keep every plot and marker aligned with the input bars. Never convert a chart marker into an order.
3. Replace the example path below with your file. The helper uses [the platform validator](../../backend_api_python/app/services/indicator_validation.py) with mock data. Review its hints and verify a short history and a constant series separately.

```sh
python scripts/contribute.py indicator --check --file library/indicators/001_quantdinger_adaptive_supertrend.py
```

A successful check reports plot and signal counts. Check lengths and warm-up values on failure. Include chart preview evidence and parameters in the PR, with account details removed.
