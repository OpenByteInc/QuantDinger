# Telegram-Supervised Order Approval

## Status and scope

This document specifies the first implementation boundary for human-supervised live order approval. It is an architecture contract, not a claim that the workflow is already implemented.

The initial rollout must run in paper/simulation mode. Live execution remains disabled until the approval workflow, risk checks, reconciliation, and broker adapter have passed tests and use an officially supported broker API.

## Non-negotiable invariants

1. Every live order requires an explicit, individual human approval.
2. Approval is necessary but never sufficient: the independent risk engine may veto an order at any time.
3. Telegram callbacks record an authorization decision only. They must never submit broker orders.
4. Only the trading worker owns broker sessions and fenced order submission.
5. The strategy evaluator, Telegram bot, HTTP request handlers, and LLM agents must not hold broker credentials or submit orders.
6. A notification outage, timeout, malformed callback, or unavailable risk service must fail closed. No implicit approval or automatic fallback is allowed.
7. Every proposal, decision, risk result, submission, broker response, and reconciliation event must be auditable and idempotent.

## Components and ownership

- **Agent coordinator:** collects bounded outputs from specialist agents and creates a structured trade proposal. Agent recommendations are advisory.
- **Proposal service (backend API):** validates and persists immutable proposal snapshots in PostgreSQL; emits versioned events through the existing event backbone/outbox pattern.
- **Telegram notification/approval adapter:** sends proposal summaries and receives callback decisions from an allowlisted Telegram user/chat. It has no broker credentials.
- **Approval service:** authenticates the Telegram actor, verifies callback integrity and expiry, enforces single-use decisions, and records the decision transactionally.
- **Independent risk engine:** revalidates account limits, exposure, order size, available funds/margin, stop-loss requirements, quote freshness, spread/slippage bounds, market status, and global kill-switch state.
- **Trading worker:** consumes approved, risk-eligible commands; claims work with the repository's lease/fencing conventions; performs final checks and idempotent broker submission; reconciles broker state.
- **Audit/event pipeline:** records immutable state transitions and correlation IDs for traceability.

PostgreSQL remains the durable source of truth. Kafka carries versioned events. Redis is not the durable approval or order ledger.

## Proposal snapshot

A proposal should include at least:

- unique proposal ID and schema version
- account and broker-connection reference (never credentials)
- instrument, side, order type, quantity, and time-in-force
- proposed entry or price constraints
- mandatory stop-loss and optional take-profit details, where supported
- estimated monetary and percentage risk
- strategy and agent-evidence references
- creation time, expiry time, and quote timestamp/source
- immutable snapshot hash and correlation ID

The approval message must show the user the material order details and risk in plain language. Do not ask the user to approve a vague signal.

## State machine

Use explicit, transactionally enforced transitions:

`DRAFT -> PENDING_APPROVAL -> APPROVED -> RISK_VALIDATED -> SUBMITTED`

Terminal or exception states include `REJECTED`, `EXPIRED`, `CANCELLED`, `RISK_REJECTED`, and `FAILED`. Broker lifecycle states such as `ACKNOWLEDGED`, `PARTIALLY_FILLED`, `FILLED`, and `CANCELLED_AT_BROKER` should be tracked separately from the approval decision.

The proposal snapshot is immutable after it is sent for approval. Any material change to instrument, side, quantity, price constraints, stop-loss, or risk creates a new proposal and requires a new approval.

## Telegram security requirements

- Configure the bot token only as a server-side secret. Never commit it, print it in logs, or request that the user paste it into chat.
- Restrict approvals to configured Telegram user IDs and chat IDs. A username alone is not an identity check.
- Use opaque, unguessable callback identifiers bound server-side to one proposal, one action, one authorized actor, and one expiry.
- Make callback decisions single-use and replay-safe; enforce this with a database transaction/unique constraint, not only in-memory state.
- Reject unknown, expired, duplicate, unauthorized, or malformed callbacks.
- Apply request-size limits and rate limits; redact tokens and sensitive callback payloads from logs.
- A callback may approve or reject only the exact immutable proposal presented. It cannot edit order parameters.
- Provide a clear confirmation response and persist the actor ID, decision, timestamp, proposal version/hash, and correlation ID.

## Approval-to-execution flow

1. Agents produce a candidate. The coordinator validates the schema and creates a proposal.
2. The proposal service persists the immutable snapshot as `PENDING_APPROVAL` and emits an approval-request event through the durable outbox.
3. Telegram sends the proposal summary with approve/reject actions and an explicit expiry.
4. The approval endpoint validates the Telegram actor and callback, then atomically records one decision. It does not call a broker.
5. For an approval, the service emits a versioned approved event. Rejection and expiry are terminal and auditable.
6. The trading worker claims the command using existing lease/fencing mechanisms and checks that it has not already been processed.
7. Immediately before submission, the worker/risk boundary revalidates proposal hash/version, approval actor, expiry, quote freshness, price deviation, spread/slippage, account limits, available funds/margin, stop-loss validity, market state, and kill switch.
8. If any check fails, do not submit. Persist a risk rejection/failure reason and notify the user.
9. If checks pass, the trading worker submits once using a stable idempotency key and records the broker acknowledgement.
10. Reconciliation compares internal order state with broker state and records fills, partial fills, rejects, cancellations, and discrepancies.

## Pause and emergency controls

A global pause/kill switch must block new entries at the server side, independently of Telegram availability. Pausing does not silently liquidate existing positions. Handling open positions must follow a separately configured, tested policy and must not be inferred from a Telegram outage.

## Failure behavior

- Telegram unavailable: proposals remain pending until expiry; no order is sent.
- PostgreSQL/outbox unavailable: do not send an approval request that cannot be durably tracked; do not execute.
- Risk engine unavailable or stale: fail closed.
- Worker lease lost or fencing token stale: do not submit.
- Broker timeout after submission: reconcile by client order ID/idempotency key before retrying; never blindly resubmit.
- Duplicate Telegram callback or event: return the recorded result without repeating side effects.

## Rollout and tests

1. Implement schema, state transitions, audit events, and callback authorization without broker submission.
2. Test unauthorized actors, forged/expired/replayed callbacks, duplicate events, concurrent approvals, immutable proposal changes, and database rollback.
3. Run end-to-end paper trading with simulated stale quotes, price movement, risk-limit breaches, worker restarts, broker timeouts, and reconciliation discrepancies.
4. Keep live execution disabled until operational monitoring, kill switch, reconciliation, and broker-specific safeguards are verified.
5. Enable live mode only with an officially supported broker API and explicit operator configuration. Each order remains individually supervised.

## Implementation note

Before adding new infrastructure, inspect and reuse the repository's existing notification, event/outbox, PostgreSQL, trading-worker, lease/fencing, idempotency, and audit patterns. Do not bypass or weaken existing live-trading safety rules. Update API contracts/OpenAPI and tests whenever an `/api/agent/v1` contract changes.
