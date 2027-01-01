# Live-trading safety guide

## Deleting a stopped strategy

The Run page uses the same deletion preview for scripts, portfolios, grids and AI investments. Stop the strategy first. A running worker, an unfinished command, a resting order or a fill awaiting accounting blocks deletion. Resolve outstanding orders and refresh the preview. The preview reads the local ledger. Check the broker separately for orders or protections placed outside QuantDinger.

- For a flat strategy, confirm deletion once. Deleting a run removes its local position, trade and log records.
- For a connected account, the owner can keep the listed positions and manage them directly in the account, or request a close of only the listed quantities. Keeping positions submits no orders. After a close, verify the fills and confirm deletion separately.
- For a signal strategy, settle the virtual positions first. This sends no broker orders.

Changes to the account or holdings invalidate the confirmation. Administrators and batch deletion cannot choose on behalf of the owner or automatically stop a strategy. Upgrade the API and trading workers together before updating clients.

## Partial market-data throttling in fixed universes

When some fixed-universe instruments or subscribed timeframes are unavailable because of throttling, the live loader preserves the structured rate-limit failure. Startup uses the existing deferred-start cooldown; running sessions wait before retrying without consuming the repeated-runtime-failure budget. Signal evaluation resumes only after the complete bundle passes the existing readiness checks. Dynamic-universe member exclusion and fixed-universe contract/warm-up failures retain their existing behavior.

This applies to both provider rate limits and local request-guard cooldowns; a `rate_limited` classification alone does not prove that the exchange returned HTTP 429. Deploy the updated backend image to the API, trading and evaluator workers. No migration is required. Strategies already marked stopped remain stopped and require operator review before restart; this fix does not cancel orders or close positions.

## IBKR shared gateway access

TWS/IB Gateway authenticates broker accounts at the server session, not by a QuantDinger user's client ID, host, port or account string. IBKR access is therefore restricted to active administrators and must also be enabled in the supported-venue policy. This includes connection/status, account reads, orders, credential creation/testing, Agent/Quick Trade calls and background execution. Workers pass the persisted owner separately from broker configuration; requests cannot override their authenticated identity. Cached clients re-check the owner's current role and status before broker operations.

This is an administrator-only boundary, not a per-tenant IBKR account integration. Non-admin IBKR credentials and existing non-admin strategies can no longer access the gateway. Administrators retain access to the server's gateway; do not grant admin merely to enable IBKR for a tenant. Multi-user IBKR service requires a separate broker-authenticated account/gateway assignment design. Other broker adapters are unchanged.

Deploy/restart the API and all trading/strategy workers together to discard old clients and enforce the policy everywhere. No database migration is required. The fix does not cancel existing broker orders or close positions; inspect/manage those through the authorized broker account before deployment if needed.

## Signal account maintenance

Signal mode maintains a simulated account, including positions from earlier runtime runs. The trading worker refreshes open positions and recently closed accounts independently of live-account position synchronization. Stopping a strategy stops new signals; it does not freeze its existing virtual exposure. This maintenance never submits real broker orders.

- Simulated liquidation applies only to linear USDT/USDC crypto swaps, using a simplified account-wide maintenance margin. It requires valid prices for every open position; the background sweep rejects crypto quotes older than 120 seconds or more than five seconds in the future. Missing prices defer liquidation instead of using entry prices. This is not an exact reproduction of a venue's margin tiers, mark-price engine, or insurance rules.
- Funding currently supports Binance and Gate USDT perpetuals only. Other venues, inverse contracts and other settlement currencies are skipped, not treated as proof of zero funding. A provider failure never substitutes another venue's rates. Binance settlement marks are preferred; when unavailable, the immediately preceding hourly close from the same venue is an explicit estimate recorded in the funding metadata.
- Each settlement replays historical fills, including additions, reductions, hedge sides and recently closed legs. Database locks and settlement identities prevent concurrent or repeated charges. Liquidation cancels resting virtual orders and records each closed instrument separately. Any simulated bad-debt forgiveness is an explicit ledger adjustment.
- Funding uses the product and venue recorded on historical fills, including quantities carried into the backfill window. Spot fills are excluded; unknown or mixed historical venues are skipped rather than inferred from today's strategy configuration. Such skipped history needs separate reconciliation.
- Runtime margin checks run before resting orders can fill and again after fills. The background sweep fetches fresh quotes after funding I/O and still checks margin if funding fails. Trade summaries include virtual funding and debt adjustments; adjustments do not count as winning or completed trades. Daily opening-equity reconstruction includes prior virtual funding.

The first sweep after deployment may append previously missing funding charges and trigger simulated liquidation. Existing trade history is not rewritten. Funding backfill defaults to seven days (`VIRTUAL_FUNDING_MAX_BACKFILL_DAYS`, bounded to 1–30); older missed settlements require separate reconciliation. The worker sweeps at most every 30 seconds, checks funding at most every five minutes per account, and rotates through accounts. `VIRTUAL_ACCOUNT_SYNC_MAX_STRATEGIES` defaults to 50 and `VIRTUAL_ACCOUNT_SYNC_BUDGET_SEC` to 60; the budget is checked between accounts, so an in-flight request may extend a sweep.

Deploy the backend and trading/evaluator workers together. No additional schema migration is required beyond the existing virtual-account and funding ledgers. The offline regression suite includes isolated PostgreSQL transactions and concurrent funding settlement; it does not certify live exchange availability or exact venue liquidation behavior.

> Forthright futures currently support manual trading only. Automated futures strategy execution is disabled; contract specification notes below are retained for future integration.

This guide defines the minimum checks before moving from backtest or signal mode to real capital. Venue, broker, region, and account type affect available products; the active catalog and account response take precedence over static examples.

## Native protection identifiers and forced closes

Binance, OKX, Bitget (UTA and Classic), Bybit and Gate native protection client IDs hash the full entry identity and protection role. Retries remain stable; long IDs and removed punctuation cannot merge different roles or entry attempts. OKX and Bitget/Bybit use ASCII alphanumeric IDs of at most 32 characters. Binance reserves room for its broker prefix within 36 characters; Gate keeps `t-` plus at most 28 ASCII characters. Exchange-returned identifiers remain authoritative for binding and reconciliation. Existing identifiers are not rewritten; this change does not authorize replaying orders whose submission outcome is unknown.

Forced-close classification uses explicit semantic fields, not arbitrary client IDs or concatenated field values. Gate's reserved `auto_deleveraging` marker maps to ADL; reserved liquidation markers (including `liq-` and `hedge-liq-`) map to liquidation. Custom `t-` text does not become forced-close evidence merely because it contains those words. HTX close-history matching also reads the native `create_date` timestamp, so fills can be bounded to the current position; unknown numeric order types are not guessed to mean ADL.

Both OKX close-history paths classify position-history types `5` and `6` as ADL, preserving the forced-close stop handling. Ordinary closes (`1`/`2`) and liquidations (`3`/`4`) retain their classifications. Deploy the backend and trading workers together. No schema migration or historical trade rewrite is required.

## Binance close-order validation

Quick Trade and strategy exits on Binance USD-M use ordinary market or limit orders in one-way mode. Both demo and live accounts omit `reduceOnly` over REST and WebSocket. Internal close intent still controls sizing and strategy allocation. Hedge mode uses the corresponding `positionSide`. Native protective orders and resting grid exits retain their venue protections. Only an explicit `-4061` permits a mode correction, once. A `-2022` does not trigger resubmission or automatic cancellation.

**An ordinary exit can open a reverse position.** A stop, another client, or a strategy can change the position after the size check. A pending limit exit can outlive the original position. Review outstanding orders when closing elsewhere. Binance may reject small exits below its minimum notional. Market exits skip the local opening-size check but still follow quantity steps and minimum quantity. Strategy market retries require an observed residual and cannot exceed the unfilled target in one-way mode.

Quick Trade and strategy workers classify the original exchange error so debug fields cannot turn a position conflict into a minimum-size rejection. If a full market exit is filled but the position still appears open, the worker waits for reconciliation without submitting another exit. Deploy the backend and trading workers together; no database migration is required. Offline contract tests cover parameter generation and rejected-order behavior, not acceptance by a live or demo account.

## Quick Trade quantity conversion

Quick Trade checks the selected exchange, environment, pair and product before a spot buy or a perpetual entry. A confirmed listing restriction is reported separately from the wallet balance. Missing metadata alone does not disable trading. The exchange may still require a separate agreement or account permission.

For an amount-based spot market buy on Binance, OKX, Bybit, Bitget, Gate or HTX, Quick Trade sends the quote amount directly. It does not require a ticker, an estimated base quantity or a second balance query. The venue checks the balance and returns actual fills. A partial fill only accounts for the quantity received. Explicit base orders, sales and strategy quantities keep their own units.

For a perpetual entry that requires quantity, the server converts margin times leverage using a verified execution stream or a book from the selected venue. A server-fetched production book can be reused for one second for the same product and pair. Demo orders never use this cache. A fresh ticker and, for Binance perpetuals, a mark within 1% of its index provide fallbacks. Books must have positive sizes, uncrossed prices and a spread no greater than 1%. The server never substitutes a browser price, another instrument or the USDT amount for a base quantity. Limit orders use their limit price. If sizing fails, the server returns HTTP 400 before configuring the account or submitting an order.

Spot sells, position closes, protection changes and live strategy risk checks keep their own execution paths. Deploy the backend and both clients for localized messages. No database migration is required.

## Strategy order latency

Live dispatch uses queue wakeups with a 200 ms polling fallback. PostgreSQL claims, account serialization and the position lock remain in effect. Binance entries can use leverage and margin mode from the same symbol's fresh position read. A configuration change with an ambiguous result still requires a separate readback.

A plain crypto market entry with an exchange order ID and no fill evidence can be saved as `sent` immediately. The worker wakes the reconciler, which processes new acknowledgements for up to four accounts concurrently and keeps each account in order. Only confirmed fills update positions. Protected entries, reductions, exits, maker orders and rebalance groups keep their inline confirmation path. Successful notifications use a bounded delivery queue with synchronous fallback.

Deploy the API, strategy runtime and order worker together. In worker logs, match `Order acknowledgement` by `pending_id`. The fields `queue_ms`, `prepare_ms` and `send_to_ack_ms` measure queue wait, preparation and the order adapter call. V2 `intent_to_ack_ms` starts when the executor receives the intent. `submit_to_ack_ms` starts at the order gateway, before the database insert. Both exclude earlier signal calculations and later settlement. Missing timestamps appear as -1. Cross-process measurements require synchronized clocks. The dispatch completion log can include fill waits and has a different end time.

## Quick Trade position and account reconciliation

Quick Trade reconstructs local exposure and fallback history from filled orders. In one-way mode (`positionSide=BOTH`, `posSide=net` or `positionIdx=0`), a trade offsets the opposite position first. Only the excess can open a new position. Local replay does not infer a reverse position from fills marked as closes or reduce-only. Verify actual exposure with the exchange because an ordinary Binance one-way exit can reverse the position. Hedge legs stay separate. Records without mode evidence retain the previous separate-leg behavior. Replaying history needs no database rewrite or extra exchange calls. Full closes still use a fresh exchange position.

Balance reads and draft leverage edits do not configure the exchange account. Configuration occurs on an explicit order path; exchange leverage may still be shared by other positions or strategies using that account and contract. OKX rechecks configured leverage, and Bitget reapplies explicit leverage requests instead of trusting a previous successful setting.

Full closes read current exchange positions, preserve the position's margin mode and normalize contract quantities before submission. An unavailable or malformed snapshot is not evidence of a flat account. Quick Trade position reads do not serve stale success responses after a refresh failure. A submitted order is not a confirmed close; residual retries require confirmed terminal order evidence and are capped by the unfilled requested quantity. Multiple same-side position rows remain blocked when the request cannot uniquely identify the position.

On OKX error `59669`, leverage configuration preserves existing conditional/protective orders by default and fails if the target leverage cannot be confirmed. `OKX_CANCEL_ALL_ALGO_ORDERS=true` explicitly enables the legacy automatic cancellation behavior, including its account-wide fallback; leave it disabled to preserve protection. Deploy the backend and trading workers together for shared adapter fixes, and deploy both desktop and mobile clients for their close/reconciliation updates. No database migration is required.

## After a manual sale or conversion

If a stopped live strategy still shows a position you closed at the exchange or broker, select **Fix position** for that symbol in the desktop or mobile strategy details. The app checks the account and open orders. You do not need to enter the sale price or quantity. This action never submits an order.

QuantDinger records a close only when the venue's fills match the position. If the balance is zero or only confirmed crypto spot dust remains and the fills are incomplete, it records a quantity adjustment without estimating realized profit or loss. A pending order, a shared position, or an unavailable balance leaves the position unchanged.

The app skips spot exits below the venue's minimum and leaves the residual in your wallet. This treatment does not apply to contracts, Hong Kong odd lots, or US fractional shares.

## Stock broker exit ownership and repeated failures

The ownership dialog and account reconciliation use the `spot` account bucket for supported stock brokers (Forthright, Tiger, Webull, IBKR and Alpaca), including `usstock` / `hkstock` strategy labels and dynamic universes stored as `mixed`. The background account mirror uses the same bucket while retaining the original asset-class identities in the strategy fill ledger. This prevents a valid equity account from appearing empty because the reader selected `swap_positions` or queried a nonexistent `mixed` allocation bucket. The mirror stores the whole credential snapshot; the dialog filters it to the strategy's symbols and includes allocations from other strategies on the same account.

Fresh ownership reads reject missing credentials, missing position buckets, malformed positions, partial snapshots and adapter errors before replacing the mirror or refreshing ownership state. Valid empty snapshots remain distinguishable from failures. Broker current prices are retained when supplied; unavailable quotes are not replaced with entry prices. Standard crypto spot and swap buckets remain separate. Independent Gate stock / Bitget Reality wallets and non-USDT crypto spot pairs are not supported by this credential-only ownership dialog: they return the existing snapshot-unavailable error instead of treating a generic USDT wallet as zero inventory. This does not disable their trading endpoints. Automated broker futures remain unsupported. Desktop and mobile share this backend endpoint. Deploy the API and trading workers together; no schema migration, trade rewrite or automatic position repair is required.

Stock broker ownership checks include both the `spot` execution bucket and the `usstock` / `hkstock` fill-ledger buckets for Forthright, Tiger, Webull and IBKR. User, credential, symbol and position-side boundaries still apply; futures and crypto exchange buckets are not added. A zero quantity after ownership or sellable-inventory caps is reported as unavailable strategy inventory before board-lot rounding, with the requested, allocated, account and capped quantities recorded in the worker log.

For unchanged, zero-fill exits rejected with local board-lot or ownership-inventory errors, the order gateway waits at least 60 seconds before allowing another ownership/rule check. The last failed order provides durable cooldown evidence across runtime restarts. Changed quantities can be checked immediately. These caps may recover after an account or catalog refresh and do not permanently mark the position as dust. Existing minimum-quantity/notional dust suppression is unchanged. Repeated identical failure notifications are deduplicated across workers; the first failure remains visible. A successful submission on the same position leg clears older close and reduce notification claims, including when recovery uses a different action; claims for other accounts, the opposite leg, or newer orders remain intact. Deploy the backend and trading/evaluator workers together; no data rewrite or schema migration is required.

Client-creation transport failures (including Forthright `serviceUnavailable`) also apply a 60-second exit cooldown, scoped to the strategy, user, credential, venue, symbol, market and position leg. Quantity changes and runtime restarts do not bypass this connectivity cooldown. Repeated failure notifications for that exit action are claimed durably once per outage, independent of the new pending-order ID or quantity; a successful submission clears the older claims so a later incident can alert again. This does not confirm a close or suppress normal submission/fill notifications. It applies only to errors marked `create_client_failed:` before submission; ambiguous order-submission outcomes must continue through reconciliation. Deploy the API, trading workers and evaluator workers together. No database migration is required, and already delivered emails are unchanged.

## Strategy order numeric validation

Live strategy sizing and the order queue reject non-finite quantities, prices and sizing inputs. Quote-to-base conversion rejects overflow and nonzero amounts that underflow to zero, instead of treating them as a flat target. Entry budget checks also reject non-finite balances, positions and calculated limits. Grid sizing skips invalid conversions and invalid normalized quantities before submission. Explicit zero targets and zero-quantity close-all requests retain their exit semantics; exits are not subject to the entry budget cap. These checks apply across the venues using the shared strategy gateway. Deploy the backend and trading workers together; no database migration is required.

## Broker order numeric validation

Alpaca, IBKR, Tiger, Webull and Forthright validate order numbers at both the HTTP entry point and the broker adapter. Required quantities, notionals and limit prices must be positive and finite; optional protection prices may be zero when disabled. NaN, infinity, negative values, booleans and malformed numbers are rejected locally. Alpaca limit-notional conversion also rejects overflow and quantities that round to zero. IBKR bracket orders and Alpaca attached protection validate their inputs before submitting the parent order. Existing share precision, HK board-lot rules and supported notional orders remain in effect. Deploy the backend and any trading workers using these adapters together; no migration is required.

## Support boundary

| Market | Current live venues | Key limit |
| --- | --- | --- |
| Crypto | Binance, Bitget, Bybit, OKX, Gate, HTX | spot and swap depend on venue and account capability |
| Exchange direct equities | Gate stock channel | retain exact currency and catalog identity; long-only |
| Exchange tokenized equities | OKX, Bybit, Bitget Reality | catalog and regional availability required; long-only |
| Exchange equity perpetuals | Binance, OKX, Bitget, Bybit, Gate | derivative exposure; exact native contract and swap rules required |
| Binance bStocks | Binance | exact catalog pair, spot semantics, and no leverage |
| USStock | Alpaca, IBKR, Tiger, Webull, Forthright | current broker strategy policy is long-only |
| HKStock | Tiger, Forthright | current broker strategy policy is long-only |
| Futures | none | automated strategy execution is disabled; Forthright manual trading only |
| Other parsed markets | none | data or backtest support does not imply live support |

HTX equity products are rejected until authoritative metadata and an execution contract are available. Mixed-market live deployment is unsupported. See [Section 18 of the Strategy API V2 guide](STRATEGY_DEV_GUIDE.md#18-deployment-and-live-boundaries) for canonical identifiers and the full boundary.

### Bitget account modes

Bitget credentials default to automatic account-mode detection. Unified accounts use UTA V3, while Classic or `hybrid` accounts use the corresponding Classic V2 spot and futures APIs. Accounts reported as `switching` or `upgrading` are temporarily blocked from trading so an order cannot be sent to the wrong account during migration. An operator may pin a credential to `uta` or `classic` with `bitget_account_mode` when automatic detection is unsuitable.

## Preflight checklist

1. **Account:** use a dedicated subaccount or low-balance account; grant required trading permissions only and disable withdrawals.
2. **Instrument:** verify venue, market type, settlement currency, native symbol, and API family.
3. **Strategy:** source, manifest, direction, and leverage declarations pass validation.
4. **Sandbox:** use the supported Linux deployment and confirm the strategy starts without a kernel-isolation or sandbox-protocol failure; never bypass that failure with in-process execution.
5. **Backtesting is optional for personal use.** If you run a backtest, review data, costs, slippage, funding, the execution ledger, and maximum drawdown.
6. **Signal:** run `signal` first and check notification frequency, time zone, and state restoration after restart.
7. **Positions:** identify manual and other-strategy holdings; resolve every unknown delta.
8. **Limits:** set notional, per-symbol, gross exposure, leverage, and loss boundaries.
9. **Incident path:** confirm an operator can stop the deployment, cancel orders, and use emergency stop.

## Resting-grid startup

Before opening an initial market position, the runner checks every funded grid cell against the venue's quantity step, minimum quantity and minimum notional. It uses the actual per-cell budget, swap leverage, contract multiplier and tick-normalized entry/exit prices. Zero-weight cells are skipped; a grid with no funded cells is rejected. Unavailable instrument rules or an untradable cell block startup, with the cell budget, requested quantity and available minimums recorded in the strategy log. The runner does not round orders up, increase capital or leverage, or reduce the grid count automatically.

A grid with no confirmed working orders must not report successful startup, unless it is deliberately paused outside its price bounds. Recovery can retain verified exit orders without opening new exposure. These checks do not reserve margin or guarantee venue acceptance. If later order placement fails after a new initial position has filled, the existing rollback path remains responsible for closing only that startup's new exposure; a failed rollback is reported separately.

## Grid order verification

The exchange-order panel reads persisted verification evidence. A refresh queues a deduplicated `reconcile` command for the trading worker; the HTTP process does not query the venue or start a grid runner. Verification uses the open-order snapshot when available, then at most 10 individual order lookups per pass. A failed or unsupported snapshot (including HTX) does not prevent an exact order lookup through the existing venue/account-mode adapter. Snapshot pagination checks the worker request budget on each page; individual lookups stop starting after eight seconds, and the REST request timeout is capped at three seconds, including routed Bitget clients. Adapter-internal metadata requests can take additional time. Large sets rotate through older evidence first. These are per-worker request budgets, not a global exchange quota.

Active results are refreshed after 30 seconds without hiding the last timestamped result while queued; orders absent from both current and historical venue responses are retried no sooner than five minutes. Confirmed terminal evidence does not expire, but account/order identity changes or newer local fill quantities invalidate it. Evidence replaces the previous audit metadata on each order rather than accumulating full snapshots in command history. A confirmed terminal status counts as verified, but pending local fill accounting is shown separately and clears when the normal accounting path catches up. Absence, an API error, and expired venue history never prove cancellation.

Confirmed zero-fill cancellations use a guarded local update; concurrent local fills prevent that update. Verification never posts trades, changes positions/cells, starts a runner or submits/cancels exchange orders. Running grids retain their existing poller/actor accounting owner. A partial/full fill not yet posted locally remains visibly pending; for a stopped grid it requires operator review, not automatic repair from this panel. No orders or holdings are deleted by verification. Contract tests cover ordinary spot and USDT swaps for Binance, OKX, Bitget (Classic/UTA), Bybit, Gate and HTX; this is not a live-account certification or support for every product family.

Deploy the updated backend and trading workers together, followed by the desktop frontend for queued/pending/terminal labels. No database migration is required. This path repairs recoverable evidence; it cannot reconstruct records already removed by the exchange's history-retention policy.

## Startup and worker recovery

`STRATEGY_RUNTIME_STARTUP_TIMEOUT_SECONDS` bounds startup readiness polling per
command (default 900 seconds, minimum 60). It includes historical-data
loading and is separate from the sandbox callback timeout. Pending readiness
polls retain the clock even when another controller claims them. Only takeover
of an expired processing claim by a different worker resets the clock. Restart
trading workers after changing this environment setting.

Polling runtimes expose readiness before their first risk or signal cycle.
Deferring a startup command stops its command heartbeat before returning it to
pending. A terminal startup failure fences and cancels the local runtime without
submitting closes or cancelling broker orders; an owned runtime lease is released
after local exit, or allowed to expire if local shutdown times out. Existing
orders and positions still require reconciliation. Deploy the worker fix before
starting a previously failed strategy again; do not repair this state by deleting
lease rows. No database migration is required.

## While running

- Monitor runtime state, order status, fills, positions, available balance, and notifications.
- An unknown reconciliation delta pauses same-side entries or additions; do not bypass that protection.
- Minimum quantity, step size, minimum notional, and available margin can change the submitted quantity.
- WebSocket improves latency; REST reconciliation remains the recovery source after disconnects.
- A strategy manages only its allocated position and must not absorb manual or other-strategy inventory.

Position-ownership checks retry transient transport failures only for read-only account snapshots. The default is one retry after a 0.5-second exponential backoff with 20% jitter, configured with `LIVE_TRADING_POSITION_SNAPSHOT_RETRIES`, `LIVE_TRADING_POSITION_SNAPSHOT_RETRY_BACKOFF_SEC`, and `LIVE_TRADING_POSITION_SNAPSHOT_RETRY_JITTER_RATIO`. If every snapshot attempt fails, entries remain fail-closed and the runtime records a temporary connectivity warning instead of assuming that the account is flat. Resting-grid entry orders are cancel-requested and reconciled, but confirmed exit, stop-loss, take-profit, and reduce-only protection remain in place. Exit orders are cancelled or rebuilt only after a fresh snapshot proves that account inventory is below the strategy or protected allocation; an unavailable snapshot or credential is not evidence that the position is flat.

Order submission uses a separate, stricter policy. A timeout, disconnect, or sent-without-ack response has an ambiguous outcome and is never submitted again directly; the durable client order id is reconciled first. Only an explicit venue response proving non-acceptance due to a rate limit or temporary market unavailability is retried, once by default, using the same stable client order id and a 0.5-second exponential backoff with 20% jitter. Configure the bounded policy with `LIVE_TRADING_ORDER_SAFE_RETRIES`, `LIVE_TRADING_ORDER_RETRY_BACKOFF_SEC`, and `LIVE_TRADING_ORDER_RETRY_JITTER_RATIO`. Authentication, permission, funding, sizing, instrument, and account-configuration rejections are not retried. Confirmed reduce-only close residuals continue to use their separate position-reconciliation policy.

Resting-grid submits persist a pending intent before contacting the venue. An unknown outcome blocks further submits for that grid until reconciliation resolves it, including after a worker restart. A missing or unreadable order ledger is not an empty ledger. Partial entry fills add only the uncovered exit quantity, preserving working exits; legitimate child exits are not treated as duplicates. Rebuilding oversized exits requires a fresh position snapshot and confirmed cancellation with racing fills posted first. Invalid position payloads are not evidence of a flat account.

Generic server errors do not prove non-acceptance: for example, [Bybit documents `10016` as a server error](https://bybit-exchange.github.io/docs/v5/error), and [Binance documents ambiguous execution status for some timeout responses](https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info). Gate spot and perpetual orders can initially be reconciled using the original custom `text` identifier; persist the returned exchange order ID as soon as it is available. Custom-ID lookup has venue retention limits, so an unresolved intent must remain blocked for manual reconciliation instead of being declared failed merely because it is old. None of these connectivity safeguards overrides an explicit user stop or a genuine configured risk exit.

### Strategy equity and shared accounts

Strategy API V2 sizes orders from the deployment's current equity: configured initial capital plus lifetime realized price P&L, minus recorded trading fees, plus signed funding and broker activities, plus unrealized P&L on strategy-owned positions. Stopping and starting a strategy or restarting a worker does not reset that ledger. The runtime uses the same lifetime basis as the equity display; marks may differ briefly as prices update. Non-positive equity provides no opening budget. If the ledger query fails, the evaluation cycle fails instead of falling back to initial capital; existing runtime-failure handling applies. This does not cancel submitted orders or liquidate holdings.

For example, equity of 36.36 with 2x leverage gives a nominal capacity of 72.72 before the existing budget buffer, costs and venue constraints, not the original 500 times 2. Percentage targets use current equity. Explicit quantities must still pass the strategy budget guard; a valid reduce-only exit is not blocked by that opening budget.

Strategy net P&L uses the strategy's own recorded fills and allocated opening/closing fees. Venue-reported order P&L remains a separate value with the venue's fee basis. When manual trades share the same venue position, the venue's average entry cost can differ from the strategy's cost. Do not replace strategy P&L, equity or position cost with that order report, and do not import manual inventory to make the figures match. Use a dedicated account/subaccount for physical separation; advanced ownership mode protects quantities but cannot separate the venue's cost basis or margin.

Confirmed order P&L saved in `qd_exchange_order_pnl` is reused while its reported quantity matches the order's recorded fills. It does not expire after five minutes or require a new venue request on page refresh or worker restart. Missing reports or changed fill quantities still use bounded reconciliation; failures for other orders do not hide matching saved results. WebSocket execution evidence is also stored in `qd_execution_events` and can be used to reconstruct reports. These reports remain display-only and do not replace the strategy ledger.

### Closing precision and floating P&L

Full-fill quantity arithmetic uses decimal addition/subtraction and absorbs only binary rounding noise at the closing fill's scale. Position writes update unrealized P&L together with quantity and price; a delayed mark cannot overwrite a changed quantity or entry cost. Live equity metrics and the equity curve derive floating P&L from the current row's quantity, entry price and mark, so an old cached profit cannot inflate equity after a close. Normal mark updates also revalue positive precision-tail rows. This does not introduce a universal small-position cutoff, delete historical trades or bulk-delete residual inventory.

### Alpaca fractional-share residuals

For live `USStock` strategies using Alpaca, a full-exit intent is not queued when the remaining strategy position is at most `0.01` shares. This prevents repeated tail-close attempts and their failure notifications. The threshold is in shares, not dollars, and is an application policy rather than a broker minimum. The position and its value remain in the ledger; skipping an intent does not record a fill or mark the position flat. Larger closes, partial reductions, entries, signal mode, other brokers, and Crypto precision are unchanged. Existing queued orders are not cancelled by this rule.

### Repeated order failures

Live pending orders have a persistent circuit for each user, credential, venue, symbol, market and operation within a strategy run. Five definitive failures in that scope stop the strategy, including portfolio legs. New order IDs, changed quantities, successful sibling legs and worker restarts do not reset it. A confirmed fill for that operation resets older failures; an acceptance alone does not, because it can later become a rejection. Duplicate terminal reports count once, and an older fill cannot erase newer failed orders. REST and private-stream rejections are both observed. A manually started new run has an independent counter.

Funding, credentials, invalid instruments/contracts, account configuration, invalid precision/board lots, risk limits and generic definitive broker rejections count. The existing aggregate protection also remains: non-batch orders count consecutive failed orders, while portfolio batches count failed rounds. A successful aggregate result does not clear any failed leg's circuit. Resting-grid errors are tracked independently by order purpose and included in the actor recovery snapshot; sibling success and transient errors cannot clear them. Grid acknowledgement alone does not reset the failure count.

Missing/incomplete market data and K-lines, price-band limits, rate limits, closed sessions, temporary connectivity failures and unknown submission outcomes do not count. Ambiguous submissions retain their original identity and reconciliation path. One-way-mode opposite-inventory guards, ownership drift, reduce-only conflicts and explicitly identified minimum-quantity/notional exit dust remain protected separately. Ignored outcomes do not clear earlier definitive failures. Existing immediate-stop handling for fatal authentication/adapter errors remains in place.

At the threshold, the run is marked stopped. New intents, queued orders and already-claimed orders that have not crossed the submission guard are blocked. A durable stop command cleans up the runtime; a command for an older runtime epoch cannot stop a restarted deployment. Requests already past the guard and submitted orders still require exchange reconciliation. Automatic stops do not liquidate positions. If an operator explicitly selects stop-and-close while the command is still pending, that request is honored through the normal close-position safeguards. Deploy the API, trading and strategy evaluator workers together; this circuit uses existing tables and requires no new migration. Fix the cause and review positions/orders before manually restarting.

The completed stop creates one in-app notice and sends the alert through each external channel enabled for the strategy: email, SMS, Telegram, Discord, or Webhook (including supported chat-platform webhooks). Targets use strategy overrides, then the user's notification settings; email can also fall back to the account address. Each channel needs its delivery configuration, such as SMTP for email or Twilio for SMS. The alert identifies the strategy and failure reason and asks for manual review before restarting. Stop notices are claimed once per run. Delivery is best-effort; one channel's failure does not prevent attempts on the others, restart the strategy, or trigger repeated alerts.

### Portfolio rebalance batches

The realtime producer claims each evaluation batch before queueing its first order. The key remains stable across worker ownership changes; a previously recorded batch is never reopened or assigned a new key to bypass sealing. Restart replays skip new submissions, while existing orders continue normal reconciliation. If queueing was interrupted, unqueued legs require review rather than automatic historical replay. This is duplicate prevention, not a guarantee that every leg completed. No existing order, trade, or holding is deleted by this recovery path.

Orders queued by one portfolio evaluation share a durable batch identifier. Dispatch is still asynchronous and does not wait for notification aggregation. Once queueing is sealed, the worker waits until every queued order has an acceptance or terminal result before assessing the batch. Batches are assessed in creation order, not reply order. A pending or unknown submission does not become a failure merely because time has passed.

Any accepted or partially/fully filled order makes the batch a success for the aggregate batch counter, even if other symbols fail. It does not reset a failed symbol/operation's separate circuit. A completed batch with no success and at least one counted definitive rejection increments the batch counter once. Five such consecutive batches stop the strategy; ten different rejected legs in one batch count as one failed batch. Repeated failures of the same leg can independently stop the strategy at five. Batches containing only ignored protective outcomes do not increment or clear the batch counter. Individual-order and batch failure units are not added together. Successful legs are not rolled back, failed legs remain visible, and this policy does not add automatic retries.

Portfolio notifications are consolidated into one snapshot per user, strategy run and batch, in both live and signal mode. Each selected channel receives one summary instead of per-order notifications. The worker claims the summary when results are available, or on its first reconciliation pass at least 30 seconds after queueing finishes. The summary distinguishes accepted, filled, partially filled, failed, cancelled and pending orders; it does not claim a complete rebalance or real fills in signal mode. Short-message channels may truncate details at their existing message limits; counts appear first, and full order records remain available in the application. Later updates do not send another batch summary. Per-order logs remain intact. Automatic-stop alerts remain separate and do not wait for a batch summary.

Batch state and notification claims persist across worker restarts. Channel delivery is independent and best-effort: a failed channel does not block the others, but a claimed summary is not automatically resent after a delivery error or a crash during sending. Delivery runs separately from order dispatch and exchange reconciliation. Apply the registered `20261121_strategy_order_batches.sql` migration before starting the updated workers. Existing queued orders without batch identifiers keep their previous per-order behavior; there is no retroactive regrouping.

### Rejected exits and notification limits

There is no universal `0.01` quantity cutoff for Crypto or other brokers. Spot residual classification uses venue quantity steps, minimum quantities and minimum notionals, and requires a fresh, unlocked account balance consistent with the strategy's allocation. Missing rules or inconsistent balances do not establish a residual. Classified inventory retains its quantity and value and is reconsidered during reconciliation.

Strategy V2 skips a repeated live exit with the same quantity after an explicit minimum-quantity or minimum-notional rejection. The latest order is checked within the same user, strategy, credential, venue, symbol, market type and position side. There is no timed retry: restarting the strategy, changing the timestamp/reason or a price movement does not requeue the same rejected quantity. A changed quantity, partial fill or subsequent order is assessed normally. No holding is rounded, deleted or recorded as filled. Signal mode, entries, native zero-quantity full closes and unrelated balance, ownership, authentication or network failures are unaffected. Generic precision, `LOT_SIZE` and `invalid amount` errors alone do not establish a small residual and are not ignored.

The first size-rejection notification is sent normally; equivalent failures are deduplicated without a time expiry, including across worker and strategy restarts. PostgreSQL arbitrates concurrent notifications. Successful submission resets earlier failure notices; failed delivery releases its claim. A database error leaves alerts enabled. All failure records remain available for inspection.

Forthright authorization failures have a separate credential-wide gate: saved `needs_sms` or an observed unlock requirement blocks new live intents and subsequent trade calls until successful manual authorization. Account reads cannot clear the gate, and pending/unknown submissions retain their reconciliation path. The first per-order authorization failure notification is retained per strategy and credential; changing symbols, quantities, actions, pending IDs or run IDs does not create another alert. Successful submission clears older authorization claims for that strategy and credential. Existing portfolio-batch summaries retain their own aggregation. See [Forthright authorization](FORTHRIGHT.md#currency-presentation-and-authorization-observations) for rollout and recovery behavior.

Except for the ordinary Binance one-way exits described above, derivative closes retain the venue's reduce-only or full-close path. Opening-order minimum notionals do not preemptively discard positions. Hong Kong odd lots remain holdings, not zero-value dust; only an explicit below-minimum rejection suppresses identical requests. This does not add an odd-lot execution channel or extend live-broker support. Existing queued orders are not cancelled. A residual that becomes tradable without changing quantity may require operator handling; there is no new automatic recovery service.

## Exchange-native flat closes

An exchange-native stop loss, take profit, liquidation, ADL event, or manual close can flatten the venue position before the normal pending-order path records the close. Position sync treats this as an account shortfall and blocks new entries or additions on that leg while keeping reconciliation and reduce-only risk controls available.

System close orders remain owned by the pending-order fill writer. Position sync defers while a close is being submitted or reconciled on the same account leg, and excludes matching completed orders from external-close history. Matching uses the credential, market, symbol, side and stored broker/client identifiers, never a parsed local numeric ID. True external fills retain their broker order IDs. Their trade and position updates commit together under the same strategy fill lock used by REST and private streams; a failed batch rolls back. This does not reconstruct missing migration history or rewrite previously duplicated trades.

QuantDinger clears the stale strategy leg only when all of these conditions hold:

- the exchange position snapshot is fresh rather than cached;
- the latest open or add fill is older than the configured grace window;
- one strategy owns the local account leg;
- every unrecorded close-side fill after the latest open or add belongs to the exact remaining quantity; and
- each fill is recorded idempotently before the local leg is removed.

If any condition is ambiguous, the ledger remains intact and the ownership block stays active for operator review. A ghost position alone does not stop the strategy process because stopping it can also stop monitoring and recovery. Stop or emergency-stop the strategy when exchange risk is still present, exposure is growing, credentials are unusable, or account truth cannot be recovered.

## Optional JEV System One entry filter

JEV is a System One model: it evaluates prepared state and typed questions into structured decisions instead of generating free-form text. Regular live strategies can use it before submitting entry orders. Quick Trade uses deterministic validation and explicit user confirmation without the AI decision filter. Strategy filter results are reduced to an auditable `PASS` or `REJECT`; exits, stop loss, take profit, and emergency risk reduction bypass the filter. If JEV is unavailable, QuantDinger falls back to the configured LLM. If neither provider is available, the order proceeds and the unavailable provider is recorded so AI failure does not disable trading.

## Equity regular-session execution

Live equity strategies evaluate trading callbacks, position protection, and portfolio risk exits only during the exchange's regular session. Existing exchange calendars handle DST, holidays, early closes, and lunch breaks; crypto spot and derivatives retain their continuous-market behavior. Heartbeats, position marking, and accepted-order reconciliation continue outside the session.

The queue boundary and each broker submission attempt check the session again. An unsubmitted instruction created outside the current continuous trading segment expires locally; it is not deferred for automatic execution at the next open. Reopening triggers a fresh evaluation of current prices and positions. A closed-session guard is not a consecutive exchange failure and does not send repeated failure notifications. Calendar lookup failure blocks new equity submissions rather than assuming the market is open.

Orders already accepted by a broker, including native brackets, remain broker-managed. Ambiguous submissions retain their client IDs and reconciliation path; this guard neither cancels them nor marks them unsubmitted. Existing broker orders from before deployment must be checked at the broker before assuming they cannot execute at the next open.

Broker-equity runtime prices retain the provider's observation timestamp through quote caching. Automatic protection, portfolio risk and daily rebalancing use prices only when that timestamp is known, no later than the evaluation time, within the configured maximum age, and within the current regular-session segment. **System Settings → Live Trading → Maximum quote age (minutes)** controls `EQUITY_QUOTE_MAX_AGE_MINUTES`: an integer from 1 to 60, default 16. The default accommodates 15-minute delayed feeds; it does not make them real-time. Delayed prices can delay local stops and differ from execution prices. Equity receipt-cache expiry uses the same window, so the shorter crypto receipt timeout does not override it. Repeated requests or cache hits never renew the provider timestamp. Missing, future, out-of-session or expired prices remain blocked; missing data does not cancel broker-accepted orders or stop reconciliation. With a delayed feed, the start of a regular-session segment may still wait until quotes from that segment arrive. Save the setting and restart the trading/runtime workers to apply it consistently across processes. Crypto and signal-mode price policies are unchanged; no database migration is required.

## Position protection during selection and rebalancing

For live Strategy V2 runs, the runtime checks the strategy ledger on the risk timer while history, selection quotes or a sandbox callback are pending. The check covers HK and US stocks, crypto spot and individual long and short swap legs. Removing a symbol from a pool does not close it. An owned position can still exit under an existing protection rule. The resting grid keeps its own execution loop.

* Each leg needs its own valid execution price. A missing quote pauses that leg and portfolio-wide equity checks. Other priced legs retain their stops. When no held leg has a usable price, the executor permits only reductions and closes.
* Only the runtime owner submits orders. A protection trigger or a change in the ledger invalidates decisions still being computed. The runtime saves trailing levels and pending exits and reconciles orders before retrying.
* If the signal sandbox terminates during evaluation with open positions, look for `strategyV2.protectionOnly`. Check the broker and pending orders before restarting. In this state only previously registered protection rules and configured deployment equity limits run. Stops implemented solely inside user callbacks cannot run independently.

Protection runs locally and requires a running worker, fresh prices and an available trading session. No Forthright conditional order is placed. Trading halts, lot sizes, exchange limits or broker rejection may prevent a fill. Update the runtime and trading workers together. No database migration is required.

## Large equity universes and market-data diagnosis

Equity quote notices distinguish idle daily probes from held-position coverage. An empty daily portfolio does not produce generic stale/recovered notices for its probe; the full-universe signal check still reports unavailable execution quotes. Missing held-position quotes warn immediately, with affected symbols, sources, ages and the configured limit. Continued or flapping outages produce at most one reminder per five minutes; recovery is logged after 60 seconds of continuously valid quotes for the monitored set. Closed sessions and flat daily portfolios clear the notice episode without claiming feed recovery. These intervals affect reporting only: execution-price filtering and risk checks still run on every cycle, and accepted broker orders continue reconciliation. Live crypto holdings use the same notice intervals with their own price freshness limit. Signal-only reporting is unchanged. Restart trading/runtime workers to apply; existing log history is retained.

Forthright multi-stock deployments may proceed when only some HK constituents lack current board-lot rules. Creation records the affected symbols; the runtime still skips their orders until valid rules are available. Single-stock deployments, universes with no validated constituent, and other broker validation failures remain blocked. Pool membership is preserved, and US stocks do not require HK board-lot metadata.

The market-catalog sync includes HK and US equities. A complete official directory deactivates absent identities within its own market/exchange scope and reactivates returned identities in one transaction. Historical records, pool membership, positions and trades are retained; inactive HK entries are hidden from the operator specification list. Partial/fallback updates never retire records. Empty or malformed directories, failed downloads, and snapshots more than 20% smaller than the active catalog fail without replacing that catalog. Nasdaq and other-listed directories must both be available. The US directory recognizes `F` (Texas Stock Exchange) and `M` (NYSE Texas), excludes test issues before exchange validation, and reports the code and symbol for unknown real listings. A complete sync also retires legacy raw `F`/`M` exchange identities while writing the canonical names; stored historical rows are retained. Deploy the backend and catalog-sync workers, then run a successful catalog sync to retire existing stale entries; no migration is required.

HK live strategy instructions for Forthright and Tiger are rounded down to whole board lots before the runtime queues them. Instructions smaller than one lot, or with unavailable lot metadata, are skipped locally with diagnostics; below-lot logs include the requested shares, lot size, target value and one-lot value in HKD. Budget checks and queued quantities use the rounded size. The worker still validates current lot rules and owned inventory before submission. Leftover funds stay in cash: the execution engine does not replace selected stocks, redistribute weights, round up or relax position limits. US fractional shares and signal-only sizing retain their existing behavior. Broker acknowledgments are displayed as submitted, not as rejections; terminal reconciliation logs record the actual broker, status, filled quantity and whether a strategy cancellation was requested, without inferring a broker cancellation reason. Deploy backend/trading workers and desktop/mobile frontends together; no migration or replay of historical orders is performed.

Live US/HK daily strategies without explicit schedules no longer wait for every constituent to have a fresh execution quote. If at least one ready constituent has a valid quote, the strategy evaluates its complete historical panel and universe, then skips each generated order whose symbol lacks a valid execution quote. This applies to entries, additions and exits; skipped intents are reported in logs and marked rejected in the session, without creating pending broker orders. Existing positions and universe membership are not removed, and normal cash/budget guards remain enforced. The signal bar is consumed once, so skipped orders are not automatically replayed when quotes recover during the same bar; the strategy reconsiders them on its next signal. If all constituent quotes are unavailable, evaluation waits and retries. Historical-candle readiness, quote-age/session checks, and runtime protection rules are unchanged.

HK execution quotes use Tencent batches of at most 100 unique symbols, with a 15-second process-local cache shared by batch consumers. Concurrent batch consumers reuse cached results. Responses are matched by security code, not response order. A failed batch ends that fetch pass; missing quotes remain unavailable and are retried on the next cycle instead of falling back to hundreds of individual requests. Tencent HK slash-separated timestamps and compact A-share timestamps are parsed in UTC+8; missing or malformed times remain unknown. Cache reuse never renews the observation time or bypasses freshness/session checks. This reduces a 702-symbol cold quote pass to eight HTTP requests, not a guaranteed latency or data-coverage SLA. Deploy the backend and trading workers together; no migration is required.

Live US/HK daily warmup accepts the declared number of distinct, valid OHLC bars even when a newer listing does not cover the full padded calendar lookback. This exception is limited to runtime warmup; historical backtests still require their requested window. Latest completed-session checks, warmup readiness, and execution-quote freshness remain enforced. A successful HTTP response does not prove that a candle is current.

Daily runtime requests share normalized start dates and completed-session cutoffs across startup clocks. The process cache retains up to `STRATEGY_SHARED_FRAME_CACHE_MAX_SIZE` streams (default 4096), subject to `STRATEGY_SHARED_FRAME_CACHE_MAX_BYTES` (default 256 MiB). Each worker has its own bound. Redis reuse still depends on cache configuration and expiration; this is not a durable historical-data store. Crypto and intraday window rules are unchanged.

HK candle-provider exceptions now permit the next configured fallback. Tencent HTTP 403/429/501 responses open a 60-second process-local cooldown to avoid repeating blocked requests for every stock in a large pool. Already in-flight requests may still fail. No fallback fabricates candles, and public-provider availability or licensed coverage is not guaranteed by this mechanism.

For daily live evaluation, `Daily signal waiting for fresh quotes` lists missing symbols, provider sources and observation ages (up to ten examples). Recovery is logged separately. `Daily signal evaluated` reports the completed signal session and intent count, including zero. Intent count is before broker submission and does not mean filled orders. Compare the same source, parameters, completed session **and strategy-owned positions** when investigating different accounts: a held stock may qualify for continued allocation while an empty account has no new-entry signal. These changes require updated strategy workers; no database migration is needed.

## Binance REST request coordination

Binance public market data and private REST clients share a request guard. With the standard Compose deployment it uses jobs Redis; standalone processes without a configured Redis endpoint use process-local coordination only. `BINANCE_REST_REDIS_URL` overrides the endpoint. All QuantDinger processes/deployments sharing an outbound IP must use the same Redis endpoint and `BINANCE_REST_NAMESPACE`. A configured coordinator outage defers requests rather than falling back to unlimited traffic. Other software using the same IP is outside this guard.

`BINANCE_REST_READS_PER_SECOND=auto` is the default. Known spot/USD-M hot reads share a rolling request-weight budget, including page-size and all-symbol costs; unsupported endpoints retain the legacy 5/1s lane fallback. An explicit positive integer retains the legacy per-lane cap for all reads. Local waits are bounded to two seconds, or six for live strategy data. `X-MBX-USED-WEIGHT-1M` at `BINANCE_REST_WEIGHT_SOFT_LIMIT=1800` defers reads until the next minute. Writes do not consume these read budgets, and successful write responses are preserved even if publishing quota feedback fails. There are no new automatic write retries. Upgrade all coordinating workers together and change old explicit `5` values to `auto`; see [policy coverage and limitations](EXCHANGE_REST_LIMITS.md).

HTTP 429/418 establishes a shared cooldown for all Binance REST traffic, including writes, based on `Retry-After` and any `banned until` timestamp (the longer deadline wins). Without a server deadline the fallback is 60/120 seconds respectively, plus one second of margin. Live hosts share a conservative scope; demo/test hosts are separate. Existing bans must still expire at Binance. Fee reconciliation remains pending and does not perform immediate retry loops; K-line retrieval does not repeatedly retry the same limited venue or label the symbol invalid. Futures execution requests the account's mark price first and fetches a generic quote only if it is unavailable.

Restart affected backend/market-data/trading workers after deploying or changing these environment settings. No migration is required. This guard reduces avoidable load; it cannot guarantee exchange availability or provide local stop execution while quotes/account REST are unavailable.

## Incident response

For non-Binance REST coordination and official venue references, see [Exchange REST limits](EXCHANGE_REST_LIMITS.md).

1. Stop new entries and additions.
2. Record deployment, account, instrument, order IDs, timestamps, and errors.
3. Compare the venue or broker's actual orders and positions; do not rely on cached UI state alone.
4. Before cancelling or reducing, confirm the action cannot cross protected manual inventory.
5. Stop the strategy or use emergency stop if risk continues to grow.
6. Do not restart until the root cause and ledger are reconciled.


## Attached protection capabilities and uncertain submissions

Manual Quick Trade validates protection before placing the entry:

| Path | Fixed TP/SL | Percentage trailing |
| --- | --- | --- |
| Binance / OKX / Bitget swaps | Native | Native; Binance accepts ratios 0.001–0.1 |
| Gate / HTX swaps | Native | Native; HTX minimum ratio 0.001 |
| Bybit swaps | Native | Percentage attachment rejected; native distance uses a different contract |
| Crypto spot | Rejected | Rejected |
| Alpaca US stocks | Native bracket/OTO | Rejected |
| IBKR US / HK stocks | Attached bracket children | Native trailing child on limit entries only |
| Tiger US / HK stocks | Native legs on limit entries only | Native trailing leg on limit entries only |
| Webull US stocks | Native combo; whole shares only | Attached trailing not integrated |
| Forthright manual orders | Unchanged; not integrated | Unchanged; not integrated |
| Agent paper orders | Rejected until simulated protection is implemented | Rejected |

API ratios use decimals (`0.02` = 2%, `0.05` = 5%). Desktop and mobile inputs use percentages (`2` = 2%) and convert once. Activation without a trailing
ratio, negative/non-finite values, and conflicting aliases are invalid.
Short-entry activation ratios of 1 or more are rejected before entry because they would produce a nonpositive activation price.
Web, Agent and MCP calls share these checks. Stock strategy protection remains
runtime-owned by default; this table concerns manual entry APIs.

Strategy percentage trailing on Bybit stays runtime-owned: its native
`trailingStop` is an absolute price distance for the account position, not a
percentage of the running extreme for a strategy allocation. HTX ratios below 0.001 and Binance ratios outside its native range stay runtime-owned rather than being silently clamped. Such markers must never be shown as native attachment. Gate and HTX native trailing uses filled contract quantities; unknown HTX position mode prevents submission. With no activation gain configured, Gate starts immediately and HTX uses the entry price as its activation threshold. Native order execution, price source and lifetime follow the venue rules; HTX uses `optimal_20`, which does not guarantee a complete fill.

Quick Trade persists the entry and `dispatching` before sending protective
legs. The reconciler serializes account/instrument mutations, reloads the row,
and claims each new cumulative-fill boundary before submission. Partial fills
use distinct stable protection IDs. A fully filled order with pending
protection remains eligible even after fee/history reconciliation finishes.
Each acknowledged leg is retained if a later leg fails.

A timeout/crash after the dispatch boundary leaves an uncertain exchange write.
It is **not automatically replayed**: the row becomes `failed` with a review
message, including any known acknowledgements. Check exchange orders and the
remaining position before repairing missing protection. Do not repeat the entry.
There is no local Quick Trade stop monitor as a fallback. Strategies retain their
existing runtime protection. Runtime protection still depends on a running
executor, usable prices and the market's execution session.

Alpaca, IBKR, Tiger and Webull distinguish confirmed protection children from parent acceptance. Alpaca requests nested children; failure of that read preserves the accepted entry. Tiger checks child orders once. Webull verifies child identities and statuses when returned in the combo response; a parent-only response remains unconfirmed. Unknown/rejected child status requires broker-side review. Both tickets display that warning without repeating the entry. Stock broker orders use their broker order views, not the crypto Quick Trade protection journal.

Stock percentage trailing cannot be combined with a fixed stop or an activation-gain parameter; a fixed take-profit is allowed. Desktop/mobile stock close tickets do not attach new opening protection. Tiger/Webull child orders use DAY validity and regular trading sessions; IBKR children use GTC. Expiration must not be mistaken for permanent coverage. Existing native order query/cancel screens are not a universal manager for every new conditional-order family: use the venue's order view to verify, modify or cancel orders not listed locally. Standalone Alpaca/Webull trailing orders, Bybit distance-based position trailing and crypto spot OCO are separate integrations, not implemented by these attached-entry controls. Forthright native strategy orders are explicitly deferred.

No database migration is required; the journal is stored in existing
`qd_quick_trades.raw_result._quick_trade` metadata. Existing `failed` protection
rows require exchange reconciliation by the operator rather than blind retries.

Deploy the backend and trading workers together with both clients. Offline adapter/receipt tests do not certify a live account, regional availability or venue execution.

References: [Gate futures](https://www.gate.com/docs/developers/apiv4/en/futures/), [HTX USDT swaps](https://huobiapi.github.io/docs/usdt_swap/v1/en/), [Tiger orders](https://docs-en.itigerup.com/docs/place-order), [Webull stock orders](https://developer.webull.com/apis/docs/trade-api/stock/), [Alpaca orders](https://docs.alpaca.markets/us/docs/orders-at-alpaca), [IBKR trailing stops](https://www.interactivebrokers.com/docs/tws-api/order-types/trailing-stop), [Bybit trading-stop](https://bybit-exchange.github.io/docs/v5/position/trading-stop),
[Binance algo orders](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order).
