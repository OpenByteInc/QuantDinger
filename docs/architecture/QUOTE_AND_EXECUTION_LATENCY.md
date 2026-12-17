# Quote delivery and execution latency

[中文](QUOTE_AND_EXECUTION_LATENCY_CN.md)

## Shared watchlist quotes

The trading-support leader in `trading-worker` owns `WatchlistQuoteCollector`.
Authenticated HTTP requests register expiring demand in the cache Redis; they
never create exchange sockets. Binance and OKX spot/swap instruments use public
last-trade tickers, including the matching 24-hour change. These are display
quotes, not strategy mark prices or private execution events.
Binance spot uses its [official market-data-only endpoint](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md),
`data-stream.binance.vision`; no private-account stream is sent there.

```text
Exchange ticker → trading-worker → cache Redis → chart-stream (WebSocket) → watchlist
Other providers → bounded REST collectors ────┘
```

`GET /api/market/watchlist/stream` uses the authenticated user's saved watchlist.
It accepts no user or asset override. An initial `snapshot` SSE frame is followed
by changed `quotes` frames and ten-second heartbeat comments. Frames contain
JSON arrays, with the existing quote fields plus `source`, `received_at_ms`,
`event_at_ms` when supplied by the exchange, `age_ms` and `stale`. Exchange and
receive age are both checked for streamed quotes; older arrivals cannot roll
back a newer ticker. No API keys or account data enter this public quote cache.

Desktop and mobile use `POST /api/indicator/chart-stream-ticket` with
`kind=watchlist` for the authenticated user's saved symbols. They send the
single-use ticket within five seconds of opening `/api/indicator/chart-stream`.
Tickets expire after 15 seconds. Clients renew after 35–42 seconds on the same
socket. The relay closes sockets without reauthorization within 55 seconds.
It groups identical subscriptions and reads distinct Redis keys in chunks
of 1,000 every 500 ms. Slow consumers retain only the latest pending frame.
Hidden pages disconnect. Incomplete snapshots trigger REST recovery after
2–3 seconds and a ten-second check thereafter. A watchlist containing any
broker-entitled instrument uses authenticated REST for the entire list.

The leader polls each active ordinary stock chart by market, symbol and
period (6–60 seconds depending on period and available capacity). A fresh
matching display quote can accompany the bar. OHLCV always comes from the
candle provider. The US display chart folds a trailing zero-volume observation
into its session bucket and preserves the provider's volume. For watchlist
display only, `yahoo:minute` samples received within 15 seconds and dated
within 90 seconds carry `snapshot_only`. Samples older than 15 seconds retain
the `stale` flag. Execution checks and broker feeds keep their own data scopes.

### Bounds and recovery

- Demand expires after 60 seconds; quotes expire after 120 seconds. A quote
  older than 15 seconds is marked stale. Missing or implausibly future exchange
  timestamps are not accepted as fresh streamed quotes. Implausibly future
  events are discarded so they cannot pin the ticker's ordering cursor; invalid
  REST payloads are isolated before publication to avoid blocking other assets.
- Each collector pass reads a rotating page of 2,000 demands and retains prior
  pages until expiry. Each viewer can request up to 500 assets. Each crypto
  socket carries up to 100 instruments. Crypto REST recovery and other markets have separate
  pools of four requests, without an unbounded pending queue. One slow provider
  cannot hold back an already available quote.
- Legacy SSE streams end after 25 seconds and revalidate authentication on reconnect.
  Each user may hold at most three stream leases. Each HTTP process permits
  `WATCHLIST_SSE_CONNECTIONS_PER_WORKER` long streams (default **1**), capped at
  `GUNICORN_THREADS - 2`. Keep the configured thread count consistent with the
  actual Gunicorn configuration. Other viewers receive a single cached frame
  and reconnect after one second; this does not request an exchange quote per
  viewer. `X-Quote-Reconnect-Ms` communicates this delay, including to cross-origin
  clients. Reserve HTTP capacity for commands and account reads.
- Redis failure returns 503 or ends the stream; clients retain their last value
  and use the REST fallback. Redis is evictable and carries no order authority.
  Proxy buffering must remain disabled for SSE (`X-Accel-Buffering: no`).

Each relay accepts up to `PUBLIC_STREAM_CONNECTIONS` ordinary subscriptions
(default 12,000), up to three per user per kind, plus 1,024 private slots.
These limits count sockets. Chart and watchlist subscriptions use separate sockets.
Run `docker compose exec -T chart-stream python -m scripts.benchmark_public_stream`
in local development to exercise 1,000, 5,000 and 10,000 loopback sockets. The
test uses isolated Redis keys, synthetic grants and 50 groups of 30 instruments.
It measures relay delivery only. Test reverse proxies, authentication, database
capacity and actual provider limits separately.

## Order acknowledgement and independent refresh

Desktop and mobile apply order, position, balance and fill-history responses
independently. A slow history request no longer delays an already returned
position or keeps the submit button busy after an acknowledged command.
Account/instrument changes invalidate old responses; unavailable balances or
positions do not become an invented zero or a confirmed close.

The quick-trade API retains submitted/filled distinctions, idempotency and
protection attachment. OKX fill confirmation can skip secondary fee-history
queries on latency-sensitive paths. Unknown fees remain `pending`, not zero;
private events and reconciliation retain responsibility for final accounting.
No background refresh automatically repeats an uncertain submission.

Desktop and mobile Quick Trade refresh account balances, positions and history
once per minute while visible. Opening or switching the panel loads a snapshot;
an acknowledged order, close or cancellation triggers one immediate sync and
restarts the minute timer. There is no repeated short-interval confirmation burst.
Orders still awaiting venue updates remain unconfirmed until a later snapshot;
external position changes can trigger a sync through private execution events,
with the minute fallback and manual refresh covering unavailable event streams.
Market quotes and order-book streams keep their independent cadence.
Desktop coalesces ordinary in-flight history queries for the same account,
symbol and market. An action-triggered sync supersedes pre-action queries,
including history, so an older snapshot cannot hide a new order. Manual refresh
also restarts the minute timer. Forced balance/position reads bypass the short
response cache; old account responses cannot overwrite the current context.

### Account change notifications

`GET /api/quick-trade/account-events` authenticates the viewer and checks credential
ownership before sending opaque revision hints over SSE. It never sends credentials,
orders or trading commands. Private event ingestion/projection and changed REST
order reconciliation publish a hint only after the database commit. Unchanged
reconciliation snapshots do not publish, including numerically equal database
decimals and exchange floats, preventing a refresh/notification loop.

Active viewers register expiring 90-second demand in cache Redis. The existing
trading-worker discovers it and owns private adapters; strategy and pending-order
accounts take priority under the adapter cap. Binance, OKX, Bybit, Bitget, Gate,
HTX, Alpaca and IBKR use their existing private adapters where connected. Tiger,
Webull and Forthright retain action-triggered reads and the minute fallback;
this change does not add private feeds for those brokers. Private execution
notifications are not a complete deposit, withdrawal or account-change feed.

Desktop/mobile coalesce bursts, wait for an in-flight command/refresh and limit
notification-triggered refreshes to one per five seconds. Hidden/unmounted panels
disconnect; account switches cancel old streams. The minute fallback remains.
SSE shares the watchlist's per-worker and per-user capacity limits; overflow returns
one revision and reconnects after at least five seconds without calling the venue.
Redis failure backs off delivery and never fails a committed trade. These cache
hints are not a durable event log or a replacement for reconciliation.

Both clients show the last successful position/balance sync time and retain the
previous data with an error state when a read fails. The separate Forthright
futures panels now use the same minute/action cadence.

Local desktop/mobile visual acceptance on 2026-12-11 used real cache notifications
and authenticated read endpoints, without placing orders. A notification published
at 14:49:52.658 Asia/Shanghai updated both position timestamps at 14:49:55 (about
three seconds). The mobile layout was also checked at 390 px. This is a single
notification-to-view sample, not order ACK/fill latency or an all-venue guarantee.

Authenticated Quick Trade order, close, cancellation and protection commands
use a request-local manual scope. Internal REST read budgets, soft weight pressure
and cached cooldowns do not block these commands or their required fresh reads.
The venue remains authoritative: actual rate-limit responses still fail the call
and update background cooldowns, without automatically replaying an order.
Authentication, execution locks, idempotency, strict position validation and
reduce-only checks remain in place. Background polling and strategy execution
retain their existing request guards; the manual scope never changes shared
client state or propagates into prewarm worker threads.

## Work before submission

Existing pooled exchange transports and instrument metadata caches are reused.
For a strategy submission that already completed derivative account
configuration, its limit/market adapter does not configure leverage again.
Reduce-only exits skip that redundant setup. Configuration is still checked on
subsequent opening submissions: another strategy or external client can change
the account, so a permanent "already configured" cache would be unsafe.

Account reads and strategy dispatch schedule best-effort, read-only transport
preparation in a two-thread pool with at most eight outstanding tasks per process.
Preparation is coalesced by user, credential configuration, symbol and market;
it never sets leverage, changes margin mode or submits orders. It is not awaited
by the balance endpoint. HTTP and trading workers have separate transport pools,
so a warm browser account does not guarantee a warm first strategy order.

OKX spot and swap balance projections share one unified-wallet read within the
same response. Leverage validation reads current leverage configuration first,
falling back to positions when unavailable; it does not cache away order safety
checks. Strategy dispatch uses a fresh, strict position read together with the
strategy ownership ledger instead of first waiting for full-account mirror
reconciliation. Exits reuse that same-order read for quantity capping. Invalid
snapshots reject the order; background reconciliation and the existing recovery
path remain in place. `Order position preflight` logs this phase separately.

Mobile quick trade passes a conversion reference only from the current order
book, received within five seconds; context changes invalidate it. Missing,
future or expired references use the existing server-side lookup/validation.
K-line timestamps are not relabelled as fresh quote timestamps. Explicit strategy
limit-price semantics and market-order execution semantics remain unchanged.

## Event-driven strategy dispatch

The gateway commits an order to PostgreSQL before publishing an advisory
`OrderIntentEventV1` wakeup on the existing Kafka topic. Notification failure
cannot roll back an accepted command. The pending-order worker wakes immediately;
its existing polling interval covers missed events and Kafka outages.

Live dispatch uses `PENDING_ORDER_ACCOUNT_CONCURRENCY` lanes (default **8**,
bounded to 1–32). Each credential has one active submission lane; a slow account
does not occupy all other lanes. SQL selects an eligible head per account before
applying the batch limit. Work is claimed in PostgreSQL before dispatch, and
runtime fencing, ownership locks, client-order IDs and retry checks remain in
force. Signal-only processing stays serial. Restart refuses to overlap an old
active dispatcher with a new one.

Private execution events wake projection after durable ingestion. Full batches
drain immediately; a 250 ms recovery poll catches persisted events whose local
notification was missed. Ledger projection remains atomic and idempotent.
These changes reduce local queue and display waits; they do not guarantee a
venue fill time or make an accepted limit order a completed trade.

## Broker acknowledgement and duplicate-click protection

Alpaca market and limit submissions return the broker's initial acknowledgement
without a fixed sleep or an extra fill query. Native protective orders retain a
status read for their attached legs. IBKR pumps order events and returns as soon
as an acknowledgement or rejection arrives, with a two-second pending timeout
cap. Fees and final fills are reconciled separately. Forthright pacing is unchanged.

Alpaca SDK objects are scoped to the user, credential and environment; HTTP
transports share socket pools without sharing mutable request sessions. Symbol
rules are cached for 60 seconds. IBKR command connections each have one owning
thread and event loop, a bounded queue of 32 calls, and a one-hour contract cache.
Execution-stream connections keep their separate callback owner. Credentials and
owner permissions are still checked; balances and positions are not cached by
this preparation layer. Account views and the dispatcher's periodic preparation
warm connections and symbol metadata before an order is submitted.

Desktop and mobile coalesce identical click bursts and lock the submitting form.
They send an optional `Idempotency-Key` to quick trade and broker order endpoints.
PostgreSQL reserves each `(user, route, key)` before submission: a completed retry
returns the original response, while a pending request or a changed body/query
returns 409. Unknown outcomes keep the reservation; they are never automatically
replayed. A deliberately new order needs a new key. This does not deduplicate
unrelated new keys, legacy clients without the header, or all close/cancel routes.

## Local paper-account acceptance (2026-12-11)

The local desktop and mobile pages submitted and closed actual paper/demo orders with
Alpaca Paper and OKX. These small samples are neither a latency SLA nor final fill latency.

| Path | Buy / open acknowledgement | Sell / close acknowledgement |
| --- | ---: | ---: |
| Desktop Alpaca AAPL, final prepared version | 260 ms | 538 ms |
| Mobile Alpaca AAPL, final prepared version | 380 ms | 831 ms |
| Desktop OKX BTC spot | 1,247 ms | 1,257 ms |
| Mobile OKX BTC perpetual | 2,117 ms | 869 ms |

Alpaca measurements cover server order handling through the persisted idempotency response.
OKX measurements cover route entry through exchange acknowledgement, before persisting that
response. Desktop Alpaca positions appeared about 950 ms after the automation click and cleared
about 1,319 ms after selling. UI observations include automation scheduling overhead and are
not precise network measurements.

Double-clicked opening intents produced one order each, checked against order logs and quantities.
All positions added by these tests were closed; pre-existing holdings and BTC dust were retained.
Isolated PostgreSQL coverage also checks concurrent duplicates, response replay, tenant isolation,
and retention of unknown outcomes without resubmission. No local TWS/Gateway was available:
IBKR connection ownership, event replies, timeout and commission paths passed regression checks,
but this acceptance does not include actual IBKR order latency.

### Bitget and Gate.io visual acceptance (2026-12-11)

Desktop and mobile each placed and closed an ETH/USDT perpetual market order on
Bitget Demo and Gate Testnet. Each opening was 0.01 ETH; rapid repeated clicks
were checked against the resulting orders and position quantities. A further
Gate mobile roundtrip verified the corrected 5x cross-margin label. Every test
position was closed, with no remaining ETH open orders. Existing BTC and XAUT
holdings were retained. Forthright was excluded at the user's request.

| Manual path | Route entry to open ACK | Route entry to close ACK |
| --- | ---: | ---: |
| Desktop Bitget | 909 ms | 908 ms |
| Mobile Bitget | 967 ms | 921 ms |
| Desktop Gate Testnet | 2,062 ms | 1,252 ms |
| Mobile Gate Testnet | 1,937 ms | 1,329 ms |

These ACK measurements exclude persistence of the final idempotency response
and are not final-fill or browser-render latency. Desktop Bitget showed the
opened position approximately 1,777 ms after the automation click; its mobile
close cleared approximately 2,790 ms after confirmation. Desktop Gate's close
cleared in approximately 1,753 ms. Cross-call stopwatch samples were discarded.

Two independent temporary Strategy API V2 runtimes each targeted a 0.01 ETH long
and then closed it through the normal intent, queue, dispatcher and fill ledger.
Both runtimes were stopped through the UI afterward. All four orders were filled
on their first attempt, and both strategy position ledgers were empty.

| Strategy path | Queue creation to claim | Worker dispatch duration | Position preflight within dispatch |
| --- | ---: | ---: | ---: |
| Bitget open | 437 ms | 2,342 ms | 788 ms |
| Bitget close | 14 ms | 1,717 ms | 386 ms |
| Gate open | 13 ms | 3,567 ms | 1,185 ms |
| Gate close | 14 ms | 2,578 ms | 852 ms |

Worker dispatch includes preparation and post-submission processing; it is not
an exchange ACK metric. Bitget private fill events were projected about 116–117 ms
after receipt. Gate fills and fees were reconciled through the REST fallback;
this run did not establish a working Gate private WebSocket fill path. The
exchange-provided Bitget fill timestamp and Gate's local fallback timestamp must
not be compared as if they were the same clock or timing boundary. These are
single roundtrip samples, not throughput, tail-latency or concurrent-account
benchmarks. Strategy execution has not achieved a universal sub-second target.

Visual checks found and corrected two display issues: Gate returns string `"0"`
for cross margin, so its positive `cross_leverage_limit` must supply the leverage
label; desktop strategy equity must refresh along with the strategy list, retain
the previous chart during transient failures, and reject late responses after a
selection change. Desktop win-rate cards also now use `trade_stats` from the
trade ledger endpoint: net exit-fill outcomes before grouping/pagination, matching
mobile trade details instead of counting a gross profit wiped out by fees as a win.
This adds one bounded-response trade query for the selected desktop strategy;
it does not change order execution or rewrite historical trades.

### Forthright authorization retest (2026-12-11)

A follow-up desktop test used the previously identified simulated securities
account and a one-share AAPL market ticket. The first request required renewed
authorization. Manual SMS verification then succeeded, but the next order was
explicitly rejected with `10005`: the broker reported that the outbound IP had
changed since authorization. The permitted unlock attempt returned `10003`,
requiring SMS verification again. The two failed route responses took 4,403 ms
and 2,027 ms; these are rejection timings, not order ACK or fill timings.

Read-only order and position checks showed no new AAPL position or working
order, and existing holdings were preserved. A stable outbound IP and renewed
authorization are required before repeating the open/close acceptance. This
retest does not certify Forthright execution latency.

## Rollout, checks and rollback

Deploy API and trading/evaluator workers from the same backend revision, then
deploy desktop and mobile. Run the normal migrations first to create
`qd_manual_order_requests`; do not deploy header-sending clients before this table
exists. Existing Kafka topic initialization and cache Redis are required for
the faster paths. Old clients can continue using `/watchlist/prices`.

Check two watched crypto assets alongside a slow stock source, hide/show the page,
disconnect/reconnect the network, and change the selected trading account while
reads are pending. Confirm that command feedback, positions and history update
independently. Measure queue-to-send and exchange ACK separately from final fill;
`Order dispatch timing` records worker duration but is not an exchange latency
benchmark. Do not verify by placing unauthorized real orders.

Focused tests cover ticker parsing/staleness, tenant isolation, HTTP capacity,
client cancellation/backoff, same-account serialization, other-account progress,
configuration reuse and delayed fees. The opt-in
`tests/integration/test_latency_dispatch_and_quotes.py` exercises actual
PostgreSQL claims/fences, Redis demand/session limits and Kafka wakeups using
`QD_TEST_POSTGRES_DSN`, `QD_TEST_REDIS_URL` and `QD_TEST_KAFKA_BOOTSTRAP` pointing
at disposable test services. Existing execution-projection and grid-fill
integration tests cover duplicate/late fill accounting.
Backend CI also runs the PostgreSQL and Redis portions against disposable
services; the Kafka transport check remains opt-in with its explicit bootstrap.
`tests/integration/test_manual_order_idempotency.py` verifies simultaneous
requests, response replay, tenant isolation and uncertain outcomes against
PostgreSQL without constructing a broker client.

For dispatch diagnosis, set `PENDING_ORDER_ACCOUNT_CONCURRENCY=1` to serialize
accounts, or `PENDING_ORDER_EVENTS_ENABLED=false` to retain polling-only wakeups,
then restart the owning workers. Set `WATCHLIST_SSE_CONNECTIONS_PER_WORKER=0` to
use only immediate shared snapshots. A full rollback uses the previous API,
worker and frontend images; do not delete or replay pending orders or fill ledgers.

## Strategy execution diagnostics

- Normal Strategy V2 cycles store `stage_latency_ms` alongside `loop_latency_ms` in the existing
  health snapshot. The stages cover order and position reads, quote acquisition, risk processing,
  signal evaluation including bar loads, and state saving. Values are sampled per run and rounded
  down to milliseconds. They exclude the heartbeat write and the wait for the next cycle.
- An idle event-driven runtime can rely on an active lease only after the current generation has
  acknowledged that lease's fencing token. An unresolved live account venue fails preflight.
  After two identical binding failures the evaluator pauses those startup attempts for 30 seconds.
  A new epoch bypasses the pause. Persistent identical startup errors are logged every 15 minutes.
- Static crypto signal strategies that price every member can share process-local last-trade
  tickers for homogeneous Binance or OKX USDT spot or swap pairs. Custom routes, changing pools
  and large portfolios retain their existing loaders. Live feeds remain separate. Missing or
  stale ticks fall back to REST. Disable sharing with `SHARED_PUBLIC_MARKET_FEED_ENABLED=0`.
- Dynamic live portfolios fetch prices through the account client for the current set of
  instruments. Mixed products and special API families also use the account client. A removed
  instrument loses its cached mark. For a stream with a REST fallback, the runtime checks the
  age again after the request and prefers fresh ticks that arrived during the wait.
- During candle finalization, the runtime rechecks readiness without advancing the bar watermark.
  Repeated missing bars use a bounded retry delay while risk ticks continue. A repeated equity
  exit failure degrades health and logs at most once a minute per unchanged reason.
- A confirmed open virtual limit order from an earlier run no longer locks the current signal
  order lane. Live and uncertain submissions retain their guards. Insufficient grid margin
  pauses fresh entries for ten seconds without delaying exits.
- Account events without a binding retain the 120-second attribution window. After two seconds,
  binding checks are spaced by one second, then by three seconds after ten seconds. A late binding
  can wait up to one extra interval plus worker scheduling time. Terminal unbound events use
  `execution_unbound` timing and do not create strategy trades.
