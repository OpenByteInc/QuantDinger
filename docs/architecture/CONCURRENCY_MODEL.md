# QuantDinger Backend Concurrency Model

This document defines how the backend should behave under concurrent users,
strategies, workers, API calls, and external providers.

## Core Principle

All operations that can mutate trading, payment, job, or account state must be
idempotent or explicitly serialized. Retrying a request must never create an
unintended duplicate order, duplicate membership activation, duplicate job, or
conflicting position row.

## Concurrency Domains

| Domain | Parallelism Allowed | Serialization Key | Required Protection |
| --- | --- | --- | --- |
| Strategy lifecycle | Different strategies may run in parallel | `strategy_id` | start/stop lock, stale status repair |
| Strategy symbol execution | Different symbols may run in parallel | `strategy_id:symbol:side` | execution lock, position reconciliation |
| Quick trade order placement | Different users/symbols may run in parallel | `user_id:credential_id:market:symbol:side` | idempotency key, client order id |
| Pending order dispatch | Multiple pending orders may run in parallel | `pending_order_id` and venue order id | claim-before-dispatch, retry dedupe |
| Grid resting orders | Different grid cells may run in parallel | `strategy_id:symbol:cell_index` | DB unique cell, fill reconciliation |
| Account mirror | One row per credential/market/instrument/side | `credential_id:market_type:inst_id:side` | upsert, no blind delete on partial data |
| Backtest jobs | Many jobs may run in parallel | `job_id` | bounded worker pool, no shared mutable state |
| Agent jobs | Many jobs may run in parallel | token + kind + idempotency key | DB unique index, replay returns same job |
| USDT payments | Many users may pay in parallel | `order_id` and tx hash | order status state machine, one activation |
| Market data cache | Reads parallel, refresh single-flight per key | cache key | stale-while-revalidate, TTL |
| SSE streams | Many read streams allowed | `job_id:user_id` | heartbeat, disconnect handling |

## Existing Protections To Preserve

- Agent jobs have `job_id` and `idempotency_key` columns with a unique index.
- Agent quick-trade and backtest routes already use idempotency helpers.
- Strategy positions and account mirror tables use uniqueness on natural keys.
- Grid cells use a unique `(strategy_id, symbol, cell_index)` constraint.
- Data providers use in-process single-flight locks for cache refresh.
- USDT orders use uniqueness to avoid active amount/address collisions.

## Gaps To Audit During Refactor

- Worker startup under Gunicorn multi-worker mode: only one process should own
  singleton workers unless a distributed lock is introduced.
- In-process locks are not enough when the app runs in multiple processes or hosts.
- Quick-trade human web routes need the same idempotency posture as Agent routes.
- Strategy restore must not start duplicate execution loops after a crash/redeploy.
- Pending-order dispatch should atomically claim work before calling exchanges.
- Exchange retry code must dedupe by `client_order_id` where the venue supports it.
- Long-running LLM/backtest endpoints should avoid blocking request threads.

## Required Patterns

### Idempotency Key

Use for any user-triggered operation that may be retried by browser, mobile app,
agent, proxy, or worker:

- order placement
- close position
- backtest submit
- USDT order create/confirm
- strategy start/stop when triggered by API

Recommended key shape:

```text
actor_id:operation:target:client_request_id
```

If the client does not supply a request id, generate a server-side key from
stable input only when duplicate replay is safe.

### Execution Lock

Use for operations that must not overlap:

```text
strategy:{strategy_id}:lifecycle
strategy:{strategy_id}:symbol:{symbol}:side:{side}
credential:{credential_id}:instrument:{inst_id}:order
```

In-process `threading.Lock` is acceptable only for single-process local mode.
Production-safe locks must use database row locks, advisory locks, or Redis locks.

### Claim Before Work

Workers must claim a row before external side effects:

1. Select eligible row.
2. Atomically transition from `pending` to `processing`.
3. Commit.
4. Call external exchange/payment/LLM.
5. Store result and final status.

No worker should call an exchange before it owns the row.

### Strategy dispatch and reconciliation

The active pending-order worker uses `PENDING_ORDER_ACCOUNT_CONCURRENCY` ordinary
threads (default 24, range 1–80) and two additional threads for closes and reductions. Within
one credential, entries wait for the active work to finish. Binance, OKX, Bybit,
Bitget, Gate and HTX can dispatch an exit on a different instrument while an
entry is waiting. Spot pairs selling the same base currency share a lane. Rows
with an unknown credential or unsupported venue retain serial handling within
their lane. These are local scheduling rules. The worker lease, database claim,
instrument lock and client order ID still protect actual submissions.

Ordinary orders rotate across venues before the SQL batch limit. The scheduler
reserves an account slot before claiming the corresponding row revision. A
single transaction skips locked or changed rows and checks each strategy's
runtime fence and failure state. Only committed claims can reach the transport.
Exits can use reserved threads immediately. `PENDING_ORDER_VENUE_CONCURRENCY`
limits ordinary submissions per venue (default 8, range 1–32).

Ordinary market entries with a confirmed venue order ID can release their slot
before the fill is available. Acknowledgement alone never adds inventory.
Reductions, protective orders, grid orders and rebalance legs keep their existing
confirmation paths. Price reads can use up to four partitions per basket with
eight shared helper threads per process. Saturated callers read locally.

For latency analysis, group `Order acknowledgement` logs by pending ID and
compare `queue_ms`, `prepare_ms` and `send_to_ack_ms`. Use `intent_to_ack_ms`
for end-to-end measurements where available. Exclude missing timings marked
`-1` and separate live executions from virtual signals. Check `Slow entry review`
by intent ID for reviews lasting at least one second. A database `sent_at`
timestamp may include fill polling or other processing after acknowledgement.

Reconcile unacknowledged submissions by the client ID sent to the venue.
For strategy orders, retry a negative lookup after five seconds, then every
30 seconds after 15 minutes and every two minutes after one hour. Quick Trade
rotates through outstanding orders so an old batch cannot starve a new fill.
After 24 hours from dispatch, a final negative lookup retires a client-ID-only
order with no fill evidence as `expired`. The local record and idempotency key
remain available for audit. No order is sent or cancelled and no position is
adjusted. A confirmed venue ID, a partial fill, a pending fee or a newer claim
prevents this transition. Keep reconciling acknowledged orders normally.

Treat a transport, authorization or account mismatch as an inconclusive read.
For Forthright, an unresolved technical failure after one day backs off to
15 minutes. Verify account, instrument, side, size and identifiers before
binding a recovered Forthright equity order.

Resting grids reconcile their own ledger. A pending entry blocks further
entries while verified inventory can still receive reduce-only coverage.
An unconfirmed exit continues to reserve coverage. Only a pending submission
with a matching saved venue, credential, market and client ID is eligible for
the 24-hour lookup deadline. Leave legacy rows without that evidence for
review. Expiry releases the reservation for a future grid cycle. It does
not cancel a resting exchange order.

When a grid risk stop triggers, pause entries and checkpoint the remaining
close actions by side. Retry only actions the order gateway did not accept,
even after a price recovery or worker handoff. Acceptance means queued.
The order worker still owns venue acknowledgement and fill reconciliation.
Record partial exit quantities with the cell transaction so the next cycle
can use the accumulated quantity within its configured budget.

The optional AI decision filter runs on live strategy entries and additions.
Close and reduce actions bypass both model evaluation and the rejection latch.
Grid, DCA and martingale variants skip model review. If no provider is
configured or both providers fail, the existing policy allows the order to
continue through the normal risk checks. Manual Quick Trade does not use this
strategy filter.

### State Machine

Order-like records should have explicit states. Avoid free-form status strings.

Suggested lifecycle:

```text
pending -> processing -> submitted -> filled
                         -> partially_filled
                         -> failed
                         -> cancelled
                         -> expired
```

Payment lifecycle:

```text
pending -> seen_on_chain -> paid -> confirmed -> fulfilled
                    -> expired
                    -> failed
```

## Rate Limits And Backpressure

- External market data providers must have per-provider timeout and retry policy.
- Exchange adapters must avoid unbounded retry loops.
- LLM calls should run through job workers for long outputs or streaming.
- SSE streams must send heartbeat events and release resources on disconnect.
- ThreadPoolExecutor sizes must be bounded and documented.

## Test Requirements

Before changing high-risk concurrency code, add or update tests for:

- duplicate API request returns existing result
- two concurrent starts do not create duplicate strategy loops
- two concurrent order attempts do not place duplicate venue orders
- pending order worker can retry after failure without duplicate fill records
- USDT confirmation can run twice and activate membership once
- agent job idempotent replay returns the same `job_id`

## Deployment Notes

Local single-process mode may rely on in-process locks. Docker/Gunicorn production
mode must not assume process-local state is globally unique. Any worker that can
create external side effects must have a single owner or a distributed lock.
