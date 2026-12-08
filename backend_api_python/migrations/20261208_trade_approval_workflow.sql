-- Durable, auditable human approval gate for proposed trades.
-- This schema stores proposals and decisions only; it does not submit broker orders.

CREATE TABLE IF NOT EXISTS qd_trade_approval_proposals (
    id BIGSERIAL PRIMARY KEY,
    proposal_key UUID NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'pending_approval',
    snapshot_json JSONB NOT NULL,
    snapshot_sha256 CHAR(64) NOT NULL,
    idempotency_key VARCHAR(160) NOT NULL UNIQUE,
    callback_token_hash CHAR(64) NOT NULL,
    telegram_chat_id BIGINT,
    telegram_user_id BIGINT,
    expires_at TIMESTAMPTZ NOT NULL,
    decided_at TIMESTAMPTZ,
    decision_user_id BIGINT,
    decision_source VARCHAR(24) NOT NULL DEFAULT '',
    execution_command_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (status IN (
        'pending_approval', 'approved', 'rejected', 'expired',
        'cancelled', 'risk_rejected', 'submitted', 'failed'
    )),
    CHECK (decision_source IN ('', 'telegram', 'web'))
);

CREATE INDEX IF NOT EXISTS idx_trade_approval_pending_expiry
    ON qd_trade_approval_proposals(status, expires_at, id);

CREATE INDEX IF NOT EXISTS idx_trade_approval_user_created
    ON qd_trade_approval_proposals(user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS qd_trade_approval_events (
    id BIGSERIAL PRIMARY KEY,
    proposal_id BIGINT NOT NULL
        REFERENCES qd_trade_approval_proposals(id) ON DELETE CASCADE,
    event_type VARCHAR(40) NOT NULL,
    actor_type VARCHAR(24) NOT NULL,
    actor_id VARCHAR(160) NOT NULL DEFAULT '',
    event_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (actor_type IN ('system', 'user', 'telegram', 'risk_engine', 'worker'))
);

CREATE INDEX IF NOT EXISTS idx_trade_approval_events_proposal
    ON qd_trade_approval_events(proposal_id, id);
