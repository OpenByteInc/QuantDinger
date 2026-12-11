# Connect a market feed without changing order execution

For backend developers and operators. Use a staging deployment with a trusted Python package and permission to serve its data to **all users of the deployment**. Leave the configuration empty to keep the existing providers. No new container, queue or database migration is required.

## Where a price goes

| Service | Responsibility | Boundary |
| --- | --- | --- |
| MarketDataService | Route quotes, batches and candles for watchlists, charts and strategy inputs. Share matching public ticks and coalesce depth reads. | Provider, venue, product and instrument identities separate cached data. The configured adapter supplies snapshots and candles. It does not replace the venue order book. |
| TradeService | Apply command priority to manual and strategy orders. Convert market amounts using execution-venue evidence. | Browser prices and research providers cannot override market sizing. Venue clients retain order submission, precision and risk checks. |
| AccountService | Isolate account reads by owner, credential, product and instrument. Invalidate snapshots on account changes and prioritise fill projection. | Balance and position cache lifetimes (8 s and 2 s) do not schedule polling. A close requiring position verification reads the bound client directly. |

Example: an OKX swap chart can show data from a licensed vendor. The indicator can change with that input. The quick trade order book and market sizing still use OKX. A matching native Binance or OKX public tick is eligible for supported production market sizing for at most one second. A demo account uses its own client. Display quotes may be marked stale and must never be used to size orders. Priority reserves capacity under contention. Venue limits and network failures still apply.

## Install an adapter

Register a factory in the provider package's `pyproject.toml` and install the package into each backend image that consumes market data.

```toml
[project.entry-points."quantdinger.market_data"]
licensed_v1 = "example_feed:build"
```

`example_feed.build(route)` receives an immutable route with `market`, `venue` and `product`. Return a thread-safe adapter. Each process builds it once per route on first use. Set provider-specific timeouts, quotas and connection reuse in the adapter. Supply secrets through the deployment's secret store and redact provider errors.

| Method | Contract |
| --- | --- |
| `get_ticker(symbol)` | A dict with positive numeric `last`, event `timestamp` in Unix milliseconds and optional `change`, `changePercent`, `stale`. |
| `get_kline(symbol, timeframe, limit, before_time, after_time)` | Return a list of dicts sorted by opening `time` in Unix seconds with numeric `open`, `high`, `low`, `close`, `volume`. Respect both optional time bounds, session calendars and the requested limit. |
| `get_tickers(symbols)` (optional) | Return a dict keyed by the requested symbols with ticker dicts as values. Without it the factory queries each symbol separately. |

## Enable and check

Set the following non-secret variable in the host `.env`. Use the same configuration for the API, collectors, evaluators and trading workers. The example names are placeholders.

```dotenv
QD_MARKET_DATA_ROUTES='[{"market":"USStock","provider":"licensed_v1"},{"market":"Crypto","venue":"okx","product":"swap","provider":"licensed_v1"}]'
```

1. Use canonical market names. For Crypto specify the venue and either `spot` or `swap`. Only matching routes change. Use a different provider name for a different data tier or price adjustment policy.
2. Recreate the affected containers using the updated image and environment. Missing or ambiguous entry points, invalid routes and duplicates fail configuration loading. Adapter creation errors surface on first use. Check the installed package and route in every process.
3. Compare a known symbol and closed candle with the provider. Check `meta.server_feed` on the indicator K-line response. When true, updated desktop and mobile charts refresh through the server and avoid mixing in a direct exchange stream. Check an unconfigured symbol or market as a control. Use paper trading to verify venue pricing and account refresh.
4. To revert, clear `QD_MARKET_DATA_ROUTES` and recreate the same processes. No data deletion is needed.

This is a deployment-wide integration. For per-user licenses or delayed tiers, add entitlement checks and separate caches by entitlement before enabling them. A new execution venue still needs a trading adapter. For more details see [quote and execution latency](QUOTE_AND_EXECUTION_LATENCY.md) and [configuration](../deployment/CONFIGURATION_REFERENCE.md).
