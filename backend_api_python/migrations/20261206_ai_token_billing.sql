-- Token billing is opt-in; legacy balances retain their existing denomination.
ALTER TABLE qd_users ALTER COLUMN credits TYPE NUMERIC(24,6);
ALTER TABLE qd_credits_log ALTER COLUMN amount TYPE NUMERIC(24,6);
ALTER TABLE qd_credits_log ALTER COLUMN balance_after TYPE NUMERIC(24,6);

CREATE TABLE IF NOT EXISTS qd_ai_meter_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL DEFAULT 1,
    config JSONB NOT NULL DEFAULT '{}',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO qd_ai_meter_config(id) VALUES (1) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS qd_ai_meter_runs (
    id UUID PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id),
    request_key VARCHAR(160) NOT NULL,
    feature VARCHAR(120) NOT NULL,
    mode VARCHAR(16) NOT NULL CHECK (mode IN ('shadow','enforced')),
    budget NUMERIC(24,6) NOT NULL CHECK (budget >= 0),
    spent NUMERIC(24,6) NOT NULL DEFAULT 0 CHECK (spent >= 0),
    held NUMERIC(24,6) NOT NULL DEFAULT 0 CHECK (held >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(user_id, request_key)
);
CREATE TABLE IF NOT EXISTS qd_ai_meter_attempts (
    id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES qd_ai_meter_runs(id),
    ordinal INTEGER NOT NULL,
    channel VARCHAR(100) NOT NULL,
    model VARCHAR(200) NOT NULL,
    price_snapshot JSONB NOT NULL,
    reserved NUMERIC(24,6) NOT NULL DEFAULT 0,
    charged NUMERIC(24,6) NOT NULL DEFAULT 0,
    quoted NUMERIC(24,6) NOT NULL DEFAULT 0,
    usage JSONB,
    response_model VARCHAR(200),
    upstream_id VARCHAR(200),
    state VARCHAR(24) NOT NULL DEFAULT 'running'
        CHECK (state IN ('running','settled','failed','unknown','released')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(run_id, ordinal)
);
CREATE INDEX IF NOT EXISTS ix_ai_meter_pending ON qd_ai_meter_attempts(state, updated_at);
CREATE INDEX IF NOT EXISTS ix_ai_meter_user_time ON qd_ai_meter_runs(user_id, created_at DESC);
