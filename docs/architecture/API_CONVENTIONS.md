# QuantDinger API conventions (OpenAPI SSOT)

This document defines the **contract rules** for QuantDinger HTTP APIs.
Machine-readable specs:

| Spec | Path | Audience |
|------|------|----------|
| Human Web API (flask-smorest) | [`docs/api/openapi.yaml`](../api/openapi.yaml) | Frontend, integrators, community |
| Agent Gateway | [`docs/agent/agent-openapi.json`](../agent/agent-openapi.json) | AI agents, MCP, automation |

Browse the human spec locally: open [`docs/api/index.html`](../api/index.html) (Redoc).

---

## 1. Two API surfaces

### Human Web API (`/api/...`)

- Authenticated with **user JWT** (`Authorization: Bearer <jwt>`) unless noted.
- Used by the QuantDinger web/mobile UI.

### Agent Gateway (`/api/agent/v1/...`)

- Authenticated with **agent tokens** (`qd_agent_...`), scoped (`R/W/B/...`).
- Documented separately; do **not** mix agent routes into the human spec without an `x-agent-only` tag.
- See [`docs/agent/AGENT_QUICKSTART.md`](../agent/AGENT_QUICKSTART.md).

### Language and localization

- Use English for routes, field names, error identifiers, OpenAPI descriptions,
  examples, source comments and operational logs across both API surfaces.
- Keep existing fields, status codes and translation keys stable. Write fallback
  messages in English. Clients should use error codes or translation keys for
  control flow and localize the display text.
- Preserve explicitly localized responses, user content, instrument names and
  provider input aliases. Do not expose credentials or raw provider exceptions
  in API errors.

---

## 2. Response envelopes

`POST /api/indicator/multi-kline` accepts an optional `before_time` (exclusive,
positive Unix timestamp in seconds) for replay charts. It bounds every requested
timeframe to the historical cutoff instead of fetching the latest candles.
The existing per-timeframe limits (1,000 series bars / 5,000 lower-timeframe bars)
still apply; omitted timestamps preserve live-chart behavior.

### Human API — success

```json
{
  "code": 1,
  "msg": "success",
  "data": { }
}
```

| Field | Type | Notes |
|-------|------|-------|
| `code` | int | **`1` = success** |
| `msg` | string | Human-readable status |
| `data` | any | Payload; may be `null` |

### Human API — error

```json
{
  "code": 0,
  "msg": "Error description",
  "data": null
}
```

HTTP status is often `400`, `401`, `403`, or `500` depending on the route.

### AI usage receipts

Admin model discovery (`POST /api/settings/ai-token-billing/discover`) is read-only.
Pass a saved `channel_id` or include a `draft` with the provider, API address
(`base_url`), and optional `api_key`. Draft discovery reuses a saved credential
only for the same provider and API address. The response contains
`{items, truncated}` and includes `draft: true` when discovery used the draft.
The connection and its models are published together by the settings save.
Unknown prices remain null. Empty credentials are omitted
from request headers, allowing public catalogues without pretending all providers
support anonymous discovery. Error `msg` values distinguish missing keys,
401/403 authorization failures, 404/405 endpoints, 429 throttling, 5xx upstream
failures, timeouts, network errors, redirects, and malformed or oversized lists.
Only allowlisted error codes are exposed; provider bodies and credentials are not.
The settings `has_key` flag indicates an encrypted key or a nonempty environment
variable value, not merely the name of an environment variable.

Blank or omitted `cache_read` / `cache_write` rates are optional and normalized
to null on save (Not applicable in the settings UI). No separate capability
checkbox is required. Input and output rates remain required for enabled
models; nonblank rates must be finite and nonnegative. A blank cache rate
does not assert provider capability or mean a zero price. The obsolete
`cache_not_applicable` field is discarded; rates are the source of truth.
Discovery fills available prices into blank fields without enabling models.
Save errors `missing_model_rate` and
`invalid_model_rate` include `{channel, model, field}` in `data`.
Unexpected nonzero usage in an unpriced cache bucket is held as `unknown`,
with its usage retained for audit. No estimated or zero-price settlement is
invented; the existing stale-hold recovery releases the reservation after
30 minutes and ignores late completions.

`GET /api/billing/ai-models` (user JWT) lists only enabled, usage-verified
models from the administrator's active channel, their credit rates, the default
model and billing-enabled flag. It never exposes provider credentials or URLs.
Interactive chat (`/api/ai/chat/message` and `/stream`), indicator generation,
strategy AI workspace turns, fast analysis, custom factor generation,
strategy review reports and marketplace share drafts accept an optional top-level
`model` ID from this list. Unavailable IDs return HTTP 400 with
`ai_model_unavailable` before inference. Selection is request-local, applies to
internal planning/generation/repair calls, and disables cross-model fallback.
Routing uses the same administrator channel whether global billing is enabled
or disabled. Without an explicit choice, the channel default is used, including
code generation and background tasks. Model output limits come from the catalogue;
legacy provider/model overrides apply only before a catalogue channel is selected.
Disabling billing stops credit debits, not model routing.

The model list may include `reasoning: {mode, options}` from saved provider
discovery metadata. No capability is inferred from a model name. OpenRouter
effort choices come from `reasoning.supported_efforts` (mandatory reasoning
excludes `none`); AtlasCloud boolean support is a thinking toggle, not an effort
scale. Interactive model-selection routes also accept `reasoning_choice` with
an explicit model. Empty/omitted leaves provider defaults unchanged. Unsupported
choices fail with `ai_reasoning_unavailable` before inference. Valid choices are
request-local and applied to both streaming and non-streaming calls on the same
selected model; no cross-model fallback or pricing changes are introduced.

Human AI responses may include an additive `ai_usage` object at the envelope
level and inside object-shaped `data`. It summarizes all model calls in that
request: `total_tokens`, disjoint `input_tokens`, `output_tokens`,
`cache_read_tokens`, `cache_write_tokens`, `calls`, and decimal-string
`charged_credits`. New calls settle from actual usage up to the available
wallet balance and remaining task budget. The platform absorbs any excess.
An Agent task that exhausted its own wallet balance can make one final inference
from the evidence it already collected, without a debit. This allowance is tied
to the debit that brought the balance to zero and never starts another task.
`usage_complete: false` means at least one provider did not return usable usage;
`total_tokens` is then null and `known_tokens` contains only verified usage.
`pending` identifies unresolved calls. Do not render unknown usage as zero.

AI SSE streams emit `data: {"ai_usage": {...}}` before their terminal event.
Clients should retain this receipt on the result, including error results.
Stored chat/code-generation messages and analysis/review results retain the
receipt for history reads. Disabling billing preserves reported usage while
charging zero credits; old records without a receipt must not invent usage.

Copilot intent classification accepts an optional owned `session_id` and returns
an opaque `routing_ticket`. Both chat transports accept this ticket at the top
level to reuse the server-authored route for the same user, session, message,
attachments, model and language for five minutes. Invalid or expired tickets
fall back to server classification; client-authored plans grant no authority.
When classification returns an unusable plan or has a recoverable failure,
both chat transports and the preflight use a server-authored read-only route.
Plain chat can answer directly, and market questions can use available research
data. This route cannot start platform workflows. Metering and terminal provider
rejections still stop the request.
The original classification receipt is included in the chat receipt. Background
conversation tasks persist that receipt and return combined routing/worker usage,
deduplicated by attempt ID. Task failures expose an allowlisted `failure` object
with `phase`, `code` and `meaning`, separately from completed tool events.

OpenAPI schemas: `HumanSuccessEnvelope`, `HumanErrorEnvelope` in `docs/api/openapi.yaml`.

### Agent Gateway — success / error

Agent routes use **`message`** (not `msg`) and **`code: 0` on success**.
Errors may include `details` and `retriable`. See `docs/agent/agent-openapi.json`.

---

## 3. Authentication

| Scheme | Header | Used by |
|--------|--------|---------|
| `HumanJWT` | `Authorization: Bearer <jwt>` | Human Web API |
| `AgentToken` | `Authorization: Bearer qd_agent_...` | `/api/agent/v1/*` only |

Obtain JWT via `POST /api/auth/login` (documented in a future migration phase).

Agent token lookup requires the owner's current database status to be `active`,
including for idempotent replays. Disabled, deleted or otherwise inactive owners
receive HTTP 401 before the handler runs. Re-enabling an account does not restore
revoked or expired tokens and disabling it does not cancel previously accepted jobs.

IBKR's server-side TWS/Gateway access is administrator-only: all `/api/ibkr/*`
operations require an administrator JWT, and credential probes, Agent calls and
workers also enforce current active-admin ownership at the client boundary.
Gateway policy denial uses `IBKR_GATEWAY_ACCESS_DENIED`; it is not proof of a
broker connection failure. Ordinary users cannot establish account ownership by
providing a host, port, client ID or account string. See the live-trading safety guide.

---

## 4. Visibility tiers

Tag or extension every operation when migrating to flask-smorest:

| Tier | OpenAPI | Who may rely on it |
|------|---------|-------------------|
| **Public** | default tag, no extension | Open-source community, third-party clients |
| **Internal** | `x-visibility: internal` | QuantDinger product; may change without notice |
| **Private** | `x-visibility: private` | Admin / sensitive; minimal public docs |

**Public modules (migration priority):** `community`, `market`, `indicator`, `backtest`, `global-market`, `health`.

**Internal / sensitive:** `strategy`, `credentials`, `billing`, `quick-trade`, broker adapters (`ibkr`, `alpaca`).

---

## 5. Naming and versioning

- Paths: lowercase, kebab-case segments (`/api/global-market/...`).
- Query params: snake_case (`page_size`, `sort_by`).
- JSON bodies: snake_case (match existing backend).
- Document **breaking** changes in PR descriptions; CI runs `oasdiff` against committed `docs/api/openapi.yaml`.
- Future human API versioning: prefer `/api/v2/...` over silent breaking changes.

---

## 6. Pagination (lists)

`GET /api/user/my-credits-log?view=statement` is an opt-in, read-only personal
statement. Complete tenant-owned AI hold/release pairs are consolidated per
attempt before counting and pagination. Pending holds remain explicitly pending;
failed/released calls show zero net charge. Orphaned or inconsistent historical
entries and non-AI transactions stay separate. Monetary values are decimal
strings. Consolidated rows have no sequential wallet balance (`balance_after`
is null), because reservations from concurrent calls may interleave. Omitting
`view` keeps the original raw ledger response. No wallet or audit entries change.

Common shape inside `data`:

```json
{
  "items": [],
  "total": 0,
  "page": 1,
  "page_size": 12
}
```

OpenAPI schema: `PaginationMeta` (fields may be inlined per route during migration).

### Strategy history reads

`GET /api/backtest/replay?run_id=...&symbol=...&limit=1500&before_time=...`
returns a candle page for a tenant-owned saved run. `symbol` must occur in that
run's provenance, review snapshots or executions. The server selects the saved
timeframe and date bounds; `before_time` is an exclusive Unix-seconds cursor.
The limit is capped at 1,500. The payload contains `candles`, `timeframe`,
`source`, `has_more`, and `next_before`. Original content-addressed OHLCV
snapshots are preferred, including bars omitted from the compact result JSON.
Missing legacy snapshots can use historical market data with the saved instrument
and venue; `source: historical_market_data` explicitly distinguishes that path
from original backtest evidence. Corrupt snapshots are not silently replaced.
The endpoint neither reruns the strategy nor submits orders.

`POST /api/backtest/review` accepts `run_id`, optional `comparison_run_id`,
`message` (1–6000 characters), optional `parent_report_id`, `language`, `model`
and `reasoning_choice`. Both successful saved runs must belong to the authenticated
user. Client-supplied source, metrics and conversation are ignored. Each immutable
answer is saved to `qd_backtest_ai_reviews`, with actual AI usage and per-run evidence
coverage. History is scoped by owner and the exact ordered run pair:
`GET /api/backtest/review/history?run_id=...&comparison_run_id=...`, optionally
with `report_id`. Opening history never invokes inference. New conversations omit
the parent; continuations are capped at 20 turns, with the latest four in model context.

New saved runs retain a sanitized `aiSourceContext` derived from executed code.
Legacy runs only use a tenant-owned historical source version whose hash matches
the saved run, otherwise source is unavailable. Current editor code is never substituted.
Analysis includes bounded samples and their coverage, along with comparison differences;
large per-instrument data-provenance lists retain counts, bounded examples and a
full-list digest rather than repeating the universe manifest in every request.
Default backtest prompts use columnar closed-trade rows (without rounding money),
16 equity samples, source, parameters, metrics and stored order-status counts.
Duplicate quantity/balance fields and detailed executions, order ledger, holdings
and rebalances are omitted by default. Execution/cost/stop or position/allocation
questions attach bounded supplemental rows; recent user questions preserve detail
for follow-ups. Coverage distinguishes omitted rows from an empty saved history.
The canonical immutable evidence prefix is budgeted independently of conversation
length. Supplemental rows, the latest four turns and the new question follow it;
Request timestamps and usage receipts never enter that prefix. Cache hits and discounted usage
remain provider-reported, not assumed or forced by unsupported cache parameters.
Unavailable assistant messages include an allowlisted `error_code` when known
(input limit, task budget, available credits, pending requests or model pricing);
raw provider exceptions and credentials are never returned to the browser.
Default evidence includes risk/tail statistics and the full scalar benchmark-relative metrics,
with units and availability/sample counts. A model may request up to three saved-data pages
(40 rows per page, bounded bytes) filtered by run, symbol, dates and offset. Only the current
owned run pair is accessible. One additional metered inference may consume those pages;
recursive retrieval is not allowed. The immutable prefix stays ahead of retrieval and history.

Answers may include up to two server-validated `experiments` (at most three declared numeric
parameters each). `POST /api/backtest/review/experiment` accepts only `run_id`, optional
`comparison_run_id`, `report_id`, and `experiment_id`; it rechecks ownership, frozen code hash,
parameter domains and constraints, and returns `data.jobId` (HTTP 202). Duplicate confirmations
reuse the same job unless the latest attempt has failed; an explicit confirmation then creates
one new attempt under the same proposal lock and retains the failed job history.
`GET` with the same identifiers restores the latest job without starting work.
The existing strategy-evolution job read/cancel endpoints track the offline experiment.
The worker compares the original parameters with one candidate on shared prepared market data,
performs chronological splits and cost stress, and creates a private independent source draft.
The result is `kind: backtest_research` with `sourceId`, `originalRunId`, `comparison`, `summary`,
`costStress` and `validationScope: retrospective`. This is not untouched out-of-sample evidence:
the analyst already saw the original interval. No automatic acceptance or live deployment occurs.
An optional `research_job_id` on the next review attaches only an owned, succeeded experiment
for that run; later turns in that conversation retain the same experiment context.
Rule/code rewrites are not executable experiments in this version.

The analysis call itself cannot mutate strategies or run tests. Failed model
calls retain actual usage; `history_saved: false` preserves the answer but blocks silent
continuation in the client. Concurrent turns create independent immutable branches.

`POST /api/strategies/review-report?id=...` additionally accepts `message`
(1–6000 characters) and optional `parent_report_id` for conversational reviews.
It returns `schema_version: 3`, `conversation`, and draft `proposals`, while calls
without `message` preserve the legacy report contract. Parent history is loaded
server-side with both user and strategy ownership filters; clients cannot supply
assistant history or evidence. Each turn refreshes the sanitized evidence and
retains its window, coverage, deployed source version/hash, model and actual
usage receipt. Conversations are capped at 20 turns; the latest six turns are
supplied as conversational context. Historical answers refer to their own snapshots.

Each turn is an immutable snapshot in the existing PostgreSQL review-report
history, not a runtime mutation. Concurrent continuations may create independent
branches; they do not overwrite one another. No inference is triggered by opening
the assistant or loading history. Failed inference has `ai.status: unavailable`
and preserves any actual usage. `history_saved: false` must be shown explicitly.
Parameter proposals bind current values and versions on the server, reject
unknown parameter names/nonfinite values/unknown evidence references, and always
set `executable: false`, `status: draft`, `validation_status: not_run` and
`requires_human_review: true`. They are advisory hypotheses, not validated tuning
or live commands. Future automation must add independent validation, version
conflict checks, authorization and rollback controls before any application.

Conversational review proposals support `kind: parameter` (existing numeric key,
server-bound current value, candidate value and `value_basis`) or `kind: rule`
(`location` and concrete `change`). Both retain the same draft-only boundary and
carry `purpose`: `execution_repair`, `strategy_experiment`, or `risk_control`.
New responses contain at most two proposals. Stored older proposals remain readable.
Assistant `evidence_refs` are server-allowlisted and displayed separately from prose;
the original saved Markdown is not rewritten when legacy citations are folded away.
Evidence facts include observed close-fill outcome counts, average winners/losers,
and the payoff-implied break-even win rate (not an optimized target or a forecast).
These are close-fill statistics, not reconstructed round trips; missing PnL is counted
explicitly and unsupported cost comparisons remain unavailable.

- `GET /api/strategies/trades?id=...&page=1&page_size=10` returns `items`,
  `total`, `page`, `page_size`, and the strategy-wide `cost_summary`.
  Page size is capped at 100. Omitting both pagination parameters preserves
  the legacy `trades`/`items` response for older clients.
- FIFO entry-fee allocation and grid order pairing still use complete ledger
  context before slicing the response. The summary is not a page subtotal;
  this change does not make accounting reads constant-time or truncate history.
- Venue P&L reads use durable database evidence for visible orders, including
  split fills outside the current page. Missing reports are queued for finite
  maintenance backfills; HTTP requests never call venue REST. A confirmed report
  is reused until its fill quantity changes. Queue unavailability leaves the
  report pending, not the trade history request failed.
- `GET /api/strategies/logs?id=...&after_id=...&limit=200` returns the newest
  bounded log window and top-level `last_id`. Clients advance this cursor even
  when tick-only rows are filtered. The live panel is a latest-200 window, not
  a lossless audit export. Existing callers may omit `after_id`.
- Both read paths verify strategy ownership before querying its history.

---

### Private adaptive AI investment reviews

The owner can request `GET /api/strategies/{sid}/ai-usage?view=decisions&action=learning`
and use `q` to search a review ID, instrument, phrase or trade reference.
This filter includes earlier self-assessments. Clients should handle absent
`learning`, `audit.tradeCycles` and `inputReceipts[].journal` fields on older rows.
Public strategy links omit the private journal, ledger snapshots and input receipts.

- Adaptive reviews use one coherent risk tick after an asynchronous quote
  scan. Settled changes in strategy-owned quantities can wake a review after
  the normal five-minute minimum, ahead of the model's scheduled review.
- A failed or empty optional lookup pauses that instrument and topic for
  one hour within the run. Pending or stale snapshots pause for 30 minutes.
  A skipped lookup reports `cooldown` in `audit.evidence` without extending
  the deadline. Expiry alone does not invoke a model. The worker can check
  the research cache for pending topics on held or watched assets. A newly
  available topic may trigger `research_ready` only for its originating cycle.
- New adaptive `rationale` entries retain the complete submitted explanation.
  Older records may contain an abbreviated explanation.
- An adaptive model can request up to two literal searches per review. Each
  returns up to three past proposals and two matching trade cycles. History
  stays within the owner's strategy and account across compatible restarts.
  Only explicit portfolio targets can request a change in exposure.
- `learning.recorded` means the runtime consumed the validated plan and saved
  its journal in one transaction. A hold can record a lesson. Confirm fills
  separately with the strategy ledger. A revision or withdrawal preserves
  the earlier event and removes its note from active memory.
- The model may set a test horizon of 1 to 8760 hours. A due test returns
  for reassessment at an eligible review, subject to market and execution
  gates. Early or unresolved opinions leave the test open. The model supplies
  the verdict, reasons, trade reflections and any change in approach.
- Cycle totals cover recorded fills. The trace shows the first and latest
  four fills, with reasons only for matched order intents. Missing fees and
  incomplete or open cycles leave the final net result unknown. Quote
  comparisons describe price changes independently of fills.

## 7. Contributing API changes

1. **New Public route** — implement with flask-smorest in `app/openapi/routes/` (or migrate existing Blueprint).
2. **Regenerate spec** — `cd backend_api_python && python scripts/export_openapi.py`
3. **Commit** — include updated `docs/api/openapi.yaml` in the same PR.
4. **Agent routes** — update `docs/agent/agent-openapi.json` separately.
5. **PR checklist** — see [CONTRIBUTING.md](../../CONTRIBUTING.md#api-documentation).

Local interactive docs (debug mode): `/api/docs/swagger` and `/api/docs/redoc` when `OPENAPI_ENABLED=true` or `PYTHON_API_DEBUG=true`.

---

## 8. Migration status

| Module | Status | Spec source |
|--------|--------|-------------|
| Health (`/`, `/health`, `/api/health`) | **Migrated** | flask-smorest |
| Agent Gateway | Hand-written OpenAPI + CI lint | `docs/agent/agent-openapi.json` |
| Human API route inventory | **Migrated** | flask-smorest auto-generated paths |
| High-risk mutations | **Typed request contracts** | `app/openapi/schemas/high_risk.py` |
| Remaining human API payloads | Incremental migration | Generic envelope with typed payloads pending |

The current high-risk contract set covers authentication, strategy lifecycle,
credential creation and deletion, billing order creation, and quick-trade order
and close operations. Remaining read models and lower-risk mutations should be
migrated incrementally without changing compatibility paths.


## Billing products and custom credit top-ups

`GET /api/billing/plans` returns `plans`, `billing`, `payment_methods` and `topup`.
Plan `product_type` is `membership` (default for existing plans) or `credits`.
Credit products add credits only; they do not mutate VIP dates, plan, lifetime
status or strategy limits. Referenced membership plans cannot be converted in
place; create a new credit product and disable the old offer instead.

`topup` contains `enabled`, `code` (`credits_custom`), `credits_per_usd`,
`min_usd`, `max_usd` and `stripe_enabled`. Administrators configure
`CREDITS_TOPUP_ENABLED`, `CREDITS_TOPUP_PER_USD`, `CREDITS_TOPUP_MIN_USD` and
`CREDITS_TOPUP_MAX_USD`. Defaults are enabled, 500 credits/USD, USD 10 minimum
and USD 1,000 maximum. Custom top-ups are excluded from referral rewards.

To create a custom top-up, POST `plan: "credits_custom"` and `amount_usd`
(a positive whole-dollar amount, for example `"20"`) to `/api/billing/stripe/create`
or `/api/billing/crypto/create`. The latter also accepts `currency` and `chain`.
The legacy `/usdt/create` route supports the same amount. Fixed products accept
only their plan code, not an overridden amount. The server computes credits,
rounds down to two decimal places, and stores a purchase snapshot on the order.
Payment retries use that snapshot even if catalogue prices or the conversion
rate change. Credit and fulfillment ledger writes commit atomically.

Custom top-up amounts and their configured minimum/maximum must be positive
integers; fractional inputs are rejected rather than rounded. Stablecoin orders
still add their unique fractional payment suffix. Customers must transfer that
exact displayed amount; credits are calculated from the integer base amount.

Stablecoin matching requires an exact smallest-unit amount. Scans exclude
transfers already credited to other orders, and a PostgreSQL transaction-level
advisory lock serializes claims of the same currency/chain/transaction. Only a
persisted `paid` order may be fulfilled. The shared scheduler starts when either
USDT or USDC payments are enabled; deploy the updated API and scheduler together.

Apply the additive columns in `backend_api_python/migrations/init.sql` when
upgrading the backend before publishing the updated clients. Existing records
remain membership products; no historical entitlements or prices are rewritten.
