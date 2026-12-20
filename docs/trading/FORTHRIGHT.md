# Forthright OpenAPI integration

Forthright (方德证券) supports US and Hong Kong securities and exact dated futures through separate saved account types. Options are excluded. Desktop and mobile use the same tenant-scoped `/api/forthright` routes.

## Connect and unlock

Enter the App ID, PKCS#8 Ed25519 or RSA private key and trading password once. The application discovers securities and futures subaccounts with `/account/list` and saves them in one database transaction. Each subaccount retains its own credential ID, market routing and unlock state. Options accounts are ignored. Reconnecting updates matching App ID/account/type records, including older records labelled sandbox, instead of creating duplicates. The login number is not necessarily the API trading account number.

Select the test or production gateway when connecting. Credentials are matched by gateway, application, trading account and account type. New records store `gateway_environment`. Older records keep `FORTHRIGHT_GATEWAY_URL`, which defaults to the test gateway. Upgrades never switch accounts to production. Strategies and account forms cannot override the address. Verify the account funding mode with the broker.

Administrators can change the two HTTPS origins and two TCP quote addresses (`host:port`) under **Settings → Supported Markets → Forthright**. Use only broker-confirmed public endpoints. These changes apply to all users of the environment through the shared `.env`. Switch trading gateways outside active trading, check open orders and verify the account again. Clearing an override restores its default.

Connecting an account only reads data. Use Unlock on the saved account before trading. Error `10003` requires SMS verification for that account type. Enter the code on the same account. The API provides no delivery receipt. If no code arrives, ask Forthright to check the registered phone and authentication settings. Do not repeat orders to trigger SMS.

Quotes and account balances can be available while trading is locked. Leave the trading password empty to use the saved value or enter a temporary override for this unlock only. Submit the SMS code for the same account only when the broker requests it. Verification never resubmits previous orders. Check the order history before placing another order.

## Bound market data and Quick Trade

- The owner must have a saved Forthright credential of the matching type. Securities route US, Hong Kong and mainland China quotes. Futures use exact dated contracts. Quote coverage does not confer trading permission. The most recently updated usable credential of each type is selected for data. Trading always requires an explicitly selected account. Deleting a credential removes eligibility on the next lookup.
- K-lines, quotes and depth use the same TCP server for each environment. When the overrides are empty, existing `FORTHRIGHT_SANDBOX_QUOTE_HOST` / `FORTHRIGHT_SANDBOX_QUOTE_PORT` and `FORTHRIGHT_QUOTE_HOST` / `FORTHRIGHT_QUOTE_PORT` settings remain effective. There is no default live feed. Use a trusted network. TCP authentication uses a temporary quote token and the application identifier.
- The trading-support leader in `trading-worker` maintains authenticated TCP subscriptions for active Forthright bindings. Prices and depth share the same 201/204 packets in the cache Redis. The cache separates users, credentials, environments and connection generations. It retains the original observation and receive times. Quotes expire after 15 seconds and unused demand after 60 seconds. The worker rechecks the credential, sends heartbeats and restores active subscriptions after a disconnect or reset.
- The pool supports 32 active connections and 128 symbols per binding. Larger scans reuse available packets without changing subscriptions. Missing symbols use bounded snapshot requests in groups of 32, then the original batch provider for missing prices. Unbound users keep their original providers. Charts and execution can have different refresh schedules. Check the source and timestamp.
- While visible, quick trade reads the shared book about once a second when streaming, every three seconds for direct snapshots and every 15 seconds for old or unavailable data. A push indicates the transport only. It does not guarantee an exchange update or order execution within one second.
- Charts start with 703 history. Each binding can subscribe to up to 24 additional symbol and period pairs on its existing TCP connection. Each 701 update replaces the open, high, low, close and cumulative volume of its candle. When a new candle arrives the client requests history to check the preceding candle. Chart updates do not change order or strategy triggers.
- Run both `trading-worker` and `chart-stream` in Compose. Route WebSocket upgrades for `/api/indicator/chart-stream` to `chart-stream:5010` and authenticated `POST /api/indicator/chart-stream-ticket` to the backend. Send the single-use ticket in the first frame within 15 seconds and renew authorization every 40 seconds. The relay batches cache reads every 200 ms and forwards changed candles only. Actual updates depend on the upstream feed. Disconnected or quiet charts fall back to HTTP refreshes after at most 15 seconds plus the polling interval.
- Historical equity replay keeps the existing split and dividend reference. Broker OHLCV replaces a window only when the complete index matches. Throttling, missing dates or mismatched sessions retain the reference series. Expired futures may have historical bars but must not provide a current mark.
- Authenticated `GET /api/forthright/market-data` takes `market_id`, `symbol` and `kind` (`instrument`, `snapshot`, `index`, `sector`, `latest`, `intraday`, `ticks`, `tick-page`). These are bounded reads. Subscription-only operations return the first data frame. Historical candles use the existing indicator endpoint. Options are excluded.
- Quick-trade depth uses `GET /api/forthright/order-book` with the selected `credential_id`, `market` and `symbol`. The server checks that exact binding and returns up to five nonzero price/size pairs per side from the current session. Empty levels are omitted. The panel marks snapshots over 30 seconds old, pauses while hidden and never substitutes another account or provider. Depth is informational and never changes an order price automatically.

## Securities orders

For regular Forthright stock orders in desktop and mobile Quick Trade, Buy and Sell submit directly after validation. Use the fee estimate to check costs and maximum size without sending an order. Broker strategy orders still require confirmation.

US share quantities support up to four decimal places. Market orders require a positive reference price. Automated stock strategies are long-only. Regular Hong Kong grey-market and US overnight orders require a DAY limit order. Preview and submission reject incompatible order types and validity periods before contacting the trading gateway.

- Securities binding reports markets, status, buy/sell restrictions and risk assessment expiry. Check again via `GET /api/forthright/restrictions`. Quick trade calls `POST /api/forthright/preview` to show maximum quantity and estimated fees for the proposed order. Estimates are distinct from settled fees and may be unavailable. The broker adapter checks account status again before placement or amendment and leaves cancellations available.
- For broker-native stock orders, supply `stockOptions` on the existing order endpoint. The ticket supports trigger orders, combined stops, OCO, time, trailing, TWAP, VWAP and grid. Use `GET /api/forthright/strategy-orders` for today's orders or `history=1` for history. `POST /api/forthright/strategy-orders/cancel` uses the broker relation ID. `POST /api/forthright/amend` modifies an eligible working limit order. Include `credential_id` and send a unique `Idempotency-Key` for each intended write. Never retry an uncertain write without reconciling it. Broker parameters and eligibility can vary by account.

### Hong Kong board lots

Enter whole lots on desktop and mobile. The ticket shows shares per lot and total shares. Submitted orders, positions, fills and order history use shares. After changing accounts or symbols, query `GET /api/forthright/instrument-rules` with `credential_id` and `symbol`. Preview and submission both validate lot size.

Administrators can sync the HKEX catalog under Settings → Market Data. Migration `20261126_instrument_board_lots.sql` adds `board_lot`, `rules_as_of` and `rules_source` to `qd_market_symbols`. Missing, future-dated or older-than-seven-day rules block submissions. Strategies round down to whole lots after applying the budget and, for sales, ownership, inventory and `enable_qty` limits. Zero sellable shares remains zero. Residual odd lots stay in the account.

## Manual futures trading and contract specifications

Forthright futures support manual orders, charts, watchlists and research backtests. Automated futures orders and live strategy deployment are disabled.

In Quick Trade, select the dated contract by `prodCode` and enter whole lots for a market or limit day order. Continuous symbols, expired contracts and contracts past their last trading day are rejected. There is no automatic roll. Orders affect the broker’s net position and can close existing exposure. Cancellation recovers `extOrderId`, `accOrderNo`, product and side from the order snapshot.

Administrators can view contract metadata from `qd_market_symbols.product_meta` via `/api/settings/instrument-catalog`. Unknown specifications stay empty. The reserved `FORTHRIGHT_FUTURES_CONTRACT_SPECS` configuration is a JSON mapping keyed by `prodCode`. Manual orders do not require it.

| Field | Meaning |
| --- | --- |
| `point_value` | Verified positive settlement-currency value of a one-point move for one contract |
| `currency` | `USD`, `HKD` or `CNY`, matching the saved futures credential |
| `data_provider` | `yfinance` or `twelvedata` |
| `data_symbol` | Provider's exact dated contract code, verified to represent the same product, expiry, currency and price scale |

The point value/currency may also be keyed by the broker's `instmntCode`, but the market-data mapping must be keyed by the exact `prodCode`. Keep historical metadata for expired contracts so outstanding fills remain reconcilable. `lotSize` and `tickSize` are not assumed to be monetary point values. No unverified multipliers or continuous-contract feed mappings are supplied by default.

## Currency presentation and authorization observations

Choose USD or HKD for asset display. Securities `fund_total.to_ccy` converts only the displayed aggregate. `fund_detail` shows available, settled and withdrawable cash separately in each original currency, including negative values. Positions and orders retain their instrument currency.

Use USD buying power for US stocks and HKD for Hong Kong stocks. Read `fund_total.enable_buy_power` in the order currency. Preserve zero and never substitute cash for a missing or mismatched value. Do not add buying power across currencies. Each strategy uses a single budget currency. Forthright handles conversion under its account rules. QuantDinger sends no FX instructions.

Futures [`/future/trade/fund_detail`](https://dev-openapi-doc.techfx88.com/zh/future/fund/fund_detail.html) reports available funds `avFund`, cash `cashBal`, net equity `netEquity`, initial margin `imargin` and maintenance margin `mmargin` in `baseCcy`. Futures `fund_total` supplies per-currency cash balances only.

Encrypted credentials store the last manual verification result and time per user. Reloading only reads this state. Broker codes `10003` and `10005` update the authorization requirement for the matching user, credential, gateway and account type. A recorded failure blocks new Strategy V2 live orders for that credential. Account queries and reconciliation remain available. Verify manually on the account page. Successful balance or position queries cannot clear the block. Stopped strategies remain stopped.

## Fills, fees and error handling

- Reconcile fills after acknowledgement. Check order status after a timeout, gateway failure or generic error `10000`. Only an explicit `10005` rejection on an unblocked credential permits one retry after unlocking with the same order identifier. Failed refreshes keep the previous position snapshot. Trading requires fresh checks.
- Securities fills combine `history_match` and `today_match` over the last 90 days. Deduplicate by trading date, market, order and fill ID. Retain partial fills after cancellation. Timestamps keep broker local time. The trading date identifies fills.
- A final securities order’s `fare_amt` is the total fee in the original currency. Allocate once by fill value before pagination only if the complete set matches the order’s instrument, side, currency, quantity and value. Mark allocations with `fee_source=order_allocation`. Confirmed zero fees remain zero. Missing details keep fees pending.
- Futures use decimal execution averages with matching cumulative quantities. Wait for missing execution details and avoid guessing the scale of `totalTrdPrc`.

## Adapter maintenance

Forthright protocol and order mappings live in `openapi_brokers/forthright.py` and `forthright_orders.py`. Decode responses as strict UTF-8. Only malformed error responses fall back to GB18030. Keep a secure backup of `CREDENTIAL_ENCRYPTION_KEY`. Remove private keys, passwords, verification codes, application IDs and account identifiers before sharing diagnostics.

[Forthright OpenAPI documentation](https://dev-openapi-doc.techfx88.com/zh/index.html)
