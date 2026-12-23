# QuantDinger CLI

[Agent Gateway](https://quantdinger.com/doc/agent/AGENT_QUICKSTART.html) · [中文接入指南](https://quantdinger.com/doc/agent/AGENT_QUICKSTART_CN.html) · [HTTP contract](https://quantdinger.com/doc/agent/agent-openapi.json)

`qd` connects your terminal and automation scripts to QuantDinger. Query markets, inspect a portfolio, manage strategies or run backtests. It requires Python 3.10+ and uses only the standard library. You can connect to a hosted account or your own deployment without installing an MCP server.

## Install and connect

In a virtual environment, run the following commands. Alternatively, install the command in an isolated environment with `uv tool install quantdinger-cli`.

```sh
python -m pip install -U quantdinger-cli
qd --version
qd --help
```

In [AI Research](https://ai.quantdinger.com/#/ai-asset-analysis?connectAI=1), open **My Agent / MCP / CLI** and create an Agent token. Start with read access (R). Use a token issued by the instance you are connecting to. Enter it at the hidden prompt, never as a command-line argument.

The examples use QuantDinger Cloud. For self-hosting, replace the address with the origin of your backend or reverse proxy, for example `http://127.0.0.1:5000`. Do not include a path. The CLI appends `/api/agent/v1` and requires HTTPS outside loopback. It follows no redirects and stores no credentials on disk.

```bash
export QUANTDINGER_BASE_URL=https://ai.quantdinger.com
qd health
read -rsp 'Agent token: ' QUANTDINGER_AGENT_TOKEN </dev/tty && echo
export QUANTDINGER_AGENT_TOKEN
qd whoami
qd capabilities --json
```

```powershell
$env:QUANTDINGER_BASE_URL = 'https://ai.quantdinger.com'
qd health
$env:QUANTDINGER_AGENT_TOKEN = [Net.NetworkCredential]::new('', (Read-Host 'Agent token' -AsSecureString)).Password
qd whoami
qd capabilities --json
```

Only `health` is public. `key` works offline. A successful health check does not verify authorization. Check `runtime.start_via_agent` and `runtime.live_trading_enabled` on the target server before broker execution.

## Read and research

```bash
qd portfolio positions --overview
qd account list
qd account balance --scope live
qd account snapshot 7
qd market price AAPL --market USStock
qd market kline BTC/USDT --interval 1h --limit 50
qd source contract
qd source templates
qd factor list
qd universe list
qd indicator validate --file indicator.py
qd billing usage --page 1
```

`portfolio positions` alone lists manual holdings. The overview and balances use the saved snapshot. Check timestamps and coverage. Account snapshots query the broker. Price and candle reads infer Crypto for /USDT pairs only. Explicitly select the market for other symbols.

With CLI 0.2.0 or later and a matching gateway, inspect a single paper holding without fetching unrelated balances. For a source checkout, install with `python -m pip install ./cli` from the repository root.

```sh
qd account balance --scope paper --symbol NVDA --market USStock --page 1 --json
```

Snapshot queries need read access without market or instrument restrictions. Filtered results omit portfolio totals. Follow `assets.next_page` for more rows. Pending or incomplete data cannot confirm that a holding is absent.

## Strategy workflow

Use an independent key for every intended write. Generate it once with `qd key` and retain it. The examples below are PowerShell. In Bash use `key=$(qd key)` for each new operation. A retry must preserve the key, input and target. Check the recorded state after a timeout before retrying. The CLI never automatically retries writes.

```powershell
$key = qd key
qd strategy create --file strategy.py --name Demo --capital 10000 --mode paper --key $key
qd strategy get 123
$key = qd key
qd backtest run --strategy 123 --start 2026-01-01 --end 2026-03-31 --key $key --wait
qd backtest result --id 456 --json
qd backtest result 456 --section executions --limit 20
$key = qd key
qd strategy start 123 --mode paper --key $key
qd strategy command 123 42
qd strategy status 123
qd strategy logs 123 --limit 20
$key = qd key
qd strategy stop 123 --confirm --key $key
```

Replace example IDs with the returned IDs. Creation saves a stopped deployment. With `--file`, source save and deployment creation are two independently idempotent requests. If the second fails, reuse `saved_source_id` with `--source` and a fresh key for corrected inputs. `--params` takes a JSON object file and replaces the deployment parameter set in a backtest. Use `-` for stdin. A deployment backtest uses its pinned source version and settings. You can also specify `--file` or `--source` with optional `--version-id`.

Backtests can consume credits. Without `--wait`, use `qd job wait JOB_ID --timeout 300` or `qd job result JOB_ID`. A polling timeout leaves the job running. `backtest batch`, `factor study` and `factor benchmark` accept their Gateway JSON body via `--file`. See the HTTP contract for fields.

## Trading

`--mode paper` is an alias for local `signal` execution. It sends no broker orders. Broker demo accounts and real accounts both use `--mode live` and the environment of the saved credential. Verify the account before starting. The following commands can move real funds.

```powershell
$key = qd key
qd strategy create --source 12 --name Reviewed --capital 10000 --mode live --credential-id 7 --key $key
qd strategy get 321
$key = qd key
qd strategy start 321 --mode live --confirm-live --key $key
```

Starting uses the saved mode and account. `starting` or `stopping` means pending. Poll `qd strategy command STRATEGY_ID COMMAND_ID` if a command ID is returned. A stop leaves positions open. Disabling Agent live trading blocks new broker starts and orders. It does not stop existing strategies or cancel previous orders. Use the runtime controls separately.

- **R** reads, **W** saves or compiles, **B** submits or cancels jobs, **T** starts and stops strategies and submits orders. Polling also needs R. Server allowlists and owner checks still apply.
- A live start requires an explicitly issued non-paper T token and both `LIVE_TRADING_ENABLED` and `AGENT_LIVE_TRADING_ENABLED`. Both default to enabled. Existing explicit settings, including `false`, win. Restart the API workers after saving the Agent live switch in Settings. Tokens still default to paper-only.
- `qd paper order --help` explains the local ledger (paper-only R+T). `qd trade order --help` explains broker Quick Trade (live R+T, credential ID and explicit confirmation). Token notional limits apply to Quick Trade. Strategies execute under their deployed risk configuration and worker policies.

## Script contract

Default output is formatted JSON except for a raw `qd key`. Add `--json` anywhere for a single JSON value on stdout. Errors go to stderr. Exit codes are 0 for success or a queued request, 2 for invalid input/configuration, 3 for transport/API errors, 4 for failed operations or polling timeouts and 130 for interruption. Inspect status before interpreting a receipt as execution. `QUANTDINGER_TIMEOUT_S` controls per-request socket timeout (default 60 seconds). Keep outputs containing portfolio data, strategy code or logs private.

## Development

From the QuantDinger repository root, run `uv tool install ./cli` or `python -m pip install ./cli`. For source tests set `PYTHONPATH=cli/src` and run `python -m unittest discover -s cli/tests`.
