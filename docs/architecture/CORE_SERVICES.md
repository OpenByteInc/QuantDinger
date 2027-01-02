# Connect a market feed without changing order execution

For backend developers and operators. Use a staging deployment with a trusted Python package and permission to serve its data to **all users of the deployment**. Leave the configuration empty to keep the existing providers. No new container, queue or database migration is required.

Signed-in charts and research use the account's market data entitlement, with Forthright as the default when Tiger is also linked. For strategy runs and quick trades, the selected account takes precedence. Quick-trade clients pass the credential ID and broker to `/api/market/price`. The server verifies ownership and returns the matching credential ID with a usable quote. Tiger supplies US and HK stock snapshots and history. Backtests use unadjusted bars with splits and dividends. Only public sources may fill gaps in that account's coverage. Missing, expired or out-of-session execution prices remain unavailable if the public quote also fails validation.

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
| `get_raw_equity_history(symbol, timeframe, start, end)` (optional) | Unadjusted equity backtest history as a pandas DataFrame with a unique ascending datetime index and columns `open`, `high`, `low`, `close`, `volume`, `split_ratio` and `cash_dividend`. Use 1 for no split and 0 for no dividend. |

The inclusive bounds use timezone-naive UTC timestamps. The end is capped at the last closed bar. Label US daily bars at UTC midnight on the trading date. Use historical trade prices and report corporate actions on their effective sessions. Backtests use yfinance when this method is absent. Once implemented, a provider failure, missing action columns or invalid prices fail the read to avoid mixing datasets. Change the registered provider name when changing datasets or adjustment conventions to isolate caches.

## Scheduling public market reads

Business services request data through the public quote or candle services. `MarketScheduler` coordinates outbound work in each backend process. Redis shares cache entries, identical equity batch fills and provider backoff across processes when enabled. Deploy the same route configuration to API and worker processes. A single deployment-wide QPS budget still belongs to the adapter or its shared rate limiter.

| Request | Scheduling and freshness |
| --- | --- |
| Portfolio, watchlist, scanners, heatmap, chart price | Cash equities share a five-second tick cache by default. A 15 ms collection window merges overlapping requests, with up to 100 symbols per batch and 2,000 outstanding symbols per lane. Default display waits are two seconds, or three for research holdings. Both allow five seconds for rate-limited native mainland China and Hong Kong feeds. Explicit deadlines and the configured fetch ceiling still apply. Late results can warm the cache. A partial batch does not trigger a single request for each missing symbol. |
| Watchlist feed | The collector checks demand every 0.5 s. Completed REST reads become eligible again after 10 s. The HTTP snapshot reuses fresh stream rows and allows three seconds for the remaining price map, or 5.5 seconds when the list includes native mainland China or Hong Kong quotes. |
| US portfolio | Regular-session validation applies to configured feed timestamps. The built-in multi-symbol loader requests regular minutes separately from extended trading. Quotes from bars or stale display fallbacks cannot mark manual equities. |
| Indicators, strategies and backtests | Each process groups identical in-flight reads by feed, venue, product, operation and priority. Candle identity includes both time bounds, limit, interval and closed-only policy. Raw corporate-action history is independent. Trading priority has separate capacity. |
| Strategy stock quotes | With Redis, simultaneous `LIVE_DATA` requests for the same set of US, HK or mainland Chinese stocks on the same route share a single in-flight provider batch across processes. Only waiters on that generation can read the response. The next scan calls the adapter again. Provider timestamps and freshness checks still apply. Redis outages and non-JSON or oversized responses (over 1 MiB) fall back to local fetching. |
| Global overview | An optional `{"market":"Overview","provider":"licensed_v1"}` route implements `get_market_overview(section)` for `indices`, `forex`, `commodities` and `crypto`. Return the existing list of dashboard rows for each section, with numeric prices and the existing names, symbols and change fields. This route needs only that method. Each section caches for 120 s and can finish independently. |

Use `quantdinger_market_dispatch_total` grouped by operation and decision to separate joined requests, local saturation, caller deadlines and provider cooldown. Explicit rate limits and access denial pause display batches for 30 s, timeouts for 5 s. HTTP timeouts and the number of network calls inside a batch remain adapter responsibilities. The scheduler does not place orders or refresh private balances.

## Strategy stock prices

Live and broker-paper runs use the strategy's trading account to select execution quotes. An Alpaca US equity run requests [latest trades](https://docs.alpaca.markets/us/reference/stocklatesttrades-1) in batches. The data subscription determines coverage. Forthright runs use the linked credential for that run and recheck outdated pushes directly with the broker. A separate Forthright connection on the same user profile does not take over another broker's strategy prices.

Only missing or unusable members pass to the configured market provider or the built-in feed. The trading worker checks the instrument, session and original observation time before accepting a price. A complete failure leaves those members unavailable. Their orders wait or are excluded, and portfolio risk checks requiring complete marks must wait. Quote routing does not change the order destination, chart data, or historical bars.

If a Forthright snapshot still yields no usable price, a repeat of the same outdated push waits five seconds before another direct check. A new observation can be checked immediately. A secondary provider that supports only single-symbol requests rotates through at most four symbols per poll. Prices kept between polls retain their original timestamps and must pass the same checks again.

The daily evaluation log reports the usable count in `priced` and the number using the secondary feed in `fallback`. A fallback notice is informational. `Live price is stale` indicates that execution prices are still missing.

## Caching and freshness

- Public market data and trading use separate HTTP pools. The built-in US equity batch loader limits follow-up reads to four symbols per batch. Missing prices take priority. Stale prices rotate through remaining slots during trading sessions. Execution freshness checks still apply.
- Watchlist viewers share instrument demand. Both event time and receipt time count toward the 15-second stale flag. Live equity execution checks the quote's trading session and age separately. The prior session's closed daily bar remains valid indicator input.
- Latest chart requests share a 300-bar window for built-in crypto requests of 100–300 bars and a 500-bar window for US equities of 100–500 bars. Historical pages, small refreshes and external providers retain the original limit. Responses served from a stale fallback include `meta.stale=true` and `meta.cache=stale`.
- Short Redis leases coalesce public reads across processes. Local coordination remains available during Redis outages. Trading and account writes never acquire these leases. Strategies and backtests can reuse a validated continuous crypto candle window across processes for 15 minutes, capped at 2,048 rows and 512 KiB compressed. Readers recheck coverage and continuity.
- Inspect `quantdinger_market_cache_reads_total` and `quantdinger_market_fetch_seconds` for cache outcomes, wait timeouts and provider latency by path.

Strategies in the same process can reuse public subscriptions for the same venue and product type. The registry prefers one connection covering the entire request and can combine up to four existing connections. If coverage is incomplete, it opens a subscription for the full set. Each strategy reads only its symbols. Combined subscriptions have independent REST fallback state. Short window updates retain validated history and return only the requested candles.

## US equity fundamentals

Market-wide jobs use active spot listings on supported US venues. Yahoo search results must
pass both symbol and venue checks before the service stores a name. A name alone cannot add an
instrument to a market-wide job. Local US search and hot lists filter out digit-leading codes
and dotted codes without a recognized venue before ranking duplicates and limiting results.
For older queues the worker checks dotted symbols against the
current listing directory, so a verified share class such as `BRK.B` remains eligible. A
market mismatch is recorded once and excluded from retry. Private pools keep their own membership.
Updating the code preserves existing catalogue rows and job history.

## Diagnose market data and order latency

- Group `quantdinger_market_source_reads_total` by provider, operation and outcome. Use `quantdinger_market_source_seconds` for latency by provider and operation. Outcomes distinguish local backoff (`cooldown`), provider throttling (`rate_limited`), `timeout`, `stale`, `empty` and `partial`. One request can touch several providers. Strategy quote checks count separately.
- Inspect `quantdinger_order_stage_seconds`. Strategy queue time (`queue`) is separate from processing time (`total`). Processing includes preparation, submissions, gaps between submissions and subsequent work. Submission latency includes client checks and network waits. The `execution_event` path measures event queueing and projection separately.
- The API metrics endpoint covers its own process or processes sharing the metrics directory. For standalone workers, search INFO logs for `Market source provider=` and `Order timing path=`. Each process logs a given provider, operation and issue at most once a minute. Order stage timings appear when queueing or processing takes at least one second.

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
