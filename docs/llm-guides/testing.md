# Test an integration without live credentials

[All tasks](README.md) · [简体中文](testing_CN.md)

Start at the repository root after [setup](README.md). Try this task with your coding assistant.

> Add a regression for invalid order quantity. Assert a structured error and zero calls to the fake broker.

1. Follow [order validation tests](../../backend_api_python/tests/test_broker_order_validation.py) for a fake client, or [market data failures](../../backend_api_python/tests/test_market_data_failure_contract.py) for simulated data outages. Use a disposable checkout without secrets.
2. Patch the dependency at the point of use. Supply deterministic time, instrument, tenant and product identity. Capture call counts and payloads in memory. For a read failure test missing data, stale data and recovery.
3. For writes, assert rejected inputs have zero side effects. For an ambiguous submission simulate reconciliation with the original client order ID. Never infer a retry is safe from a timeout.

```sh
python scripts/contribute.py testing --check
```

Report input, expected result, actual result and side effects. If a real client initializes, stop and fix the patch target. Use the broker or data guide for implementation work.
