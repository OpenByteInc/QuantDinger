# Copilot research tasks

The first master-agent workflow lives in `services/copilot_agent`. Original
assistants and their routes remain unchanged. Trusted adapters call the same
`BacktestReviewService` and `backtest_research` experiment service. No assistant
UI, user-installed prompt skill, or arbitrary model-provided tool name executes
code or grants permissions.

## Conversational agent

The main AI Research chat routes existing-strategy and saved-backtest requests to
`ConversationGraph`. Its model chooses one registered tool per transition, reads
the observation, and decides the next tool or final answer. The original chat
session owns the assistant message; checkpoints update that same message
transactionally. There is no separate research workspace entry or required form.

Registered tools: `task.status`, `strategy.list`, `strategy.read`, `backtest.list`,
`backtest.read`, `backtest.analyze`, `backtest.experiment`. Lists are owner-filtered,
paginated and bounded. Reads and reports use existing owner-bound services.
The static tool instructions precede append-only observations; tool observations
are capped at 30,000 characters and the whole decision context at 90,000.
Prior conversation context and resource IDs support follow-up questions.
The planning read retains scalar risk/benchmark metrics, cost assumptions, data-quality
metadata and saved-trade aggregates. It sends at most eight representative trades,
four equity points and a 4,000-character frozen source outline, with explicit coverage
and truncation flags. Deeper evidence remains available through the backtest specialist.
For date, parameter and cost comparisons, `backtest.read` accepts
`view: configuration`: only frozen settings, parameters, execution assumptions,
compatibility and data provenance are returned. The default `summary` view keeps
the metrics and samples. This avoids paying for two unrelated trade/code bundles
when the user only needs a settings comparison.
The selected model's configured maximum output applies to planning, portfolio
reviews, specialist calls and the final response. The meter snapshots that value
for each provider request. All steps share the turn's credit budget. Budget
rejections keep their original cause. Markdown newlines and
nullable unused decision fields are accepted without a second model call, while
ambiguous answer/action objects and unregistered actions are rejected.

An unchanged portfolio review from Assets reads one owner-scoped snapshot and
requests a Markdown answer without a separate classification or planning call.
Missing snapshots return a localized recovery message without calling a model.
The meter validates non-streaming decisions and review responses before charging.
Rejected outputs retain their usage records with zero debit.

A bare AtlasCloud HTTP 400 `bad request` has been observed to accept an identical
replay. The planner permits one same-request retry for this narrow opaque-rejection
signature, not for explicit validation errors, generation failures or timeouts.
Each attempt settles and re-enters normal metering/admission; no tools are replayed,
no provider/model/settings are changed, and repeated rejection ends the turn.
Rejection logs retain a canonical payload hash and shape, not prompt bodies or keys.
This is bounded recovery, not a claim that the upstream gateway's cause is known.

Proposal/report/task handles are tool-only context. User-facing answers describe
proposal titles and parameter changes; known opaque proposal handles are replaced
at the presentation boundary and in assistant prose history. Structured resources
and exact approval arguments retain canonical identifiers. Backtest numbers and
numeric evidence are not suppressed.

An experiment pauses in `approval` with the exact stored proposal and a
task/round/call-bound approval token. Only an authenticated confirmation of that
token resumes it. Refreshing, model text and stale approval clicks cannot approve
a different experiment. After a child experiment completes, the model receives
its measured result and continues the same conversation. Draft links are optional
artifact access, not a replacement for invoking capabilities.

This slice exposes strategy inspection and backtest analysis/experimentation.
Indicator authoring, live operations and strategy evolution are not yet registered
tools. Existing standalone module assistants and main-chat creation flows remain.

## Legacy bounded task API

An owned, successful saved backtest is the entry artifact. A goal invokes the
analysis skill. With explicit `validate: true`, the first server-validated numeric
parameter proposal invokes one offline comparative experiment; without a valid
proposal the task ends with analysis only. A completed experiment is passed to
the comparison skill. The adjusted private source draft and review reports are
the original modules' artifacts, not duplicate assets. This is a bounded workflow,
not yet a general free-form planner across all five modules.

Indicator authoring, live-run review, general strategy code editing, autonomous
multi-round searches, and automatic live deployment are not exposed by this
workflow. Future capabilities must add trusted adapters, tenant checks, budgets,
idempotency tests and explicit effects before becoming selectable by a planner.

## Runtime and recovery

LangGraph owns typed state and conditional node dispatch. Each invocation executes
one finite node and exits; application JSON checkpoints in PostgreSQL own recovery
between nodes. This does **not** use an in-memory saver or claim native LangGraph
checkpoint replay/time-travel. `qd_copilot_research_tasks` is the source of truth.
A PostgreSQL session advisory lock serializes each task's workers. An AI queue
worker performs inference; the existing backtest queue runs experiments. Polling
releases the AI worker between checks. Beat redelivers pending tasks every 30 s.

Checkpointed inference intent precedes an external call. If a worker disappears
after intent but before the result checkpoint, recovery marks the task as needing
attention instead of repeating a potentially billable call. Actual receipt data
remains readable from the token ledger even without a report. This intentionally
does not promise exactly-once external inference.

Child experiment lookup precedes submission; an existing failed job is not
automatically retried. Cancelled root tasks reject late checkpoints, suppress
further steps and cooperatively cancel their child. Already completed draft
artifacts remain. Cancellation does not promise to abort a provider request
already in flight or erase its actual cost.

## Limits and routing

- Two active tasks per user and a one-hour task deadline (renewed on approval).
- Conversational tasks permit up to ten tool rounds; each experiment needs its
  own confirmation. The legacy task workflow permits one experiment and two
  analysis/comparison calls. Existing provider attempt limits remain in effect.
- Shared token-meter request key per root task; the user credit limit and the
  administrator's run limit both apply. The limit covers AI credits, not a promise
  of external exchange/account fees. No exchange operations are supported.
- Only channel/model identifiers are persisted, never provider keys. Each worker
  step revalidates the approved model and reasoning capability. Context variables
  carry routing and billing in background workers without fabricated HTTP globals.
- Evidence compression and stable-prefix construction remain in the shared review
  service. Raw market data is not copied into task checkpoints.

## API / UI

`POST /api/ai/research-tasks` requires a human login and `Idempotency-Key`.
Inputs: `run_id`, `goal`, optional `validate`, `budget`, `model`,
`reasoning_choice`, `language`. The server loads evidence and conversation itself.
`GET /api/ai/research-tasks` lists 30 owned tasks; `GET /.../<id>` reads status,
artifacts and usage; `POST /.../<id>/cancel` requests cancellation. Reads never
launch work. All cross-user identifiers are rejected.

Main chat JSON and SSE transports both attach an `agent_task` action to the
persisted assistant message. `AgentTaskCard` polls status in place and displays
tool progress, exact-proposal confirmation, results, cancellation and actual usage.
`POST /.../<id>/approve` requires `approval_token`. Conversation tasks use a shared
200-credit ceiling, further constrained by the administrator's configured limit.
The intent endpoint signs a five-minute routing ticket bound to the authenticated
owner, session, message, attachments, model and language. Chat can reuse that
server-authored plan; unsigned client plans remain untrusted. Its verified routing
receipt is persisted on the task, included in the total usage and deducted from
the remaining worker budget. The UI shows one combined receipt and collapsible
tool progress, keeping proposal confirmation visible. Failures identify the phase
and an allowlisted cause without changing successful tool events. Existing historical
messages are not rewritten or assigned guessed routing charges.
The client also identifies failed events in historical completed tasks as partial
results. Settled background tasks refresh the account balance once per receipt
change. Refreshing a conversation never approves a pending experiment.
`task.status` reports the target task's error as `task_error`, not a failed tool
invocation; successfully inspecting an earlier failure is a successful new step.
Routing failures return a retryable error and any available usage receipt without
issuing a routing ticket. The client stops the turn instead of falling through to
another generic-chat model request; direct chat transports also stop on routing
failure. Provider details are not exposed as user-facing routing messages.

## Deployment and verification

Install the locked requirements and apply `20261206_copilot_agent.sql` through the
existing migration role. Run the AI/maintenance Celery worker, backtest worker
and Beat with the matching code version. Task submission is disabled when Celery
is disabled; there is no hidden in-process research loop.

Tests: `test_copilot_conversation.py`, `test_ai_copilot_latency.py`,
`test_copilot_research_graph.py` and `test_copilot_research_postgres.py`.
The latter requires `QD_TEST_POSTGRES_DSN` and creates/removes only random test
schemas. Frontend behavior tests live in `tests/unit/agentTaskCard.test.mjs`
and `tests/unit/researchTasks.test.mjs`.
