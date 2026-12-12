# Add or test a factor

[All tasks](README.md) · [简体中文](factor_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Add a test showing that changing a close outside a three-bar momentum lookback leaves the result unchanged. Use synthetic prices and leave production code alone if it passes.

1. Read [the registry](../../backend_api_python/app/services/factors/registry.py) and [factor tests](../../backend_api_python/tests/test_factor_registry.py). For this example, use closes `[1, 100, 101, 102, 110]`, then replace only `1` with `999`. Both results should be approximately `0.10`.
2. For a new built-in, define its stable ID, input fields, parameter bounds, direction and warm-up. Check [catalog exposure](../../backend_api_python/app/services/factors/catalog.py) and avoid collisions with vendor factors.
3. Test exactly enough history, one bar too few, missing fields and a mixed panel. For fundamentals use only observations published by the evaluation time.

```sh
python scripts/contribute.py factor --check
```

Supply hand-calculated values and a regression test. If the lookback changes, check whether a period of N returns needs N+1 prices.
