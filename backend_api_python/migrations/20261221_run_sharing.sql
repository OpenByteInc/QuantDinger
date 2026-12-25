CREATE TABLE IF NOT EXISTS qd_run_shares (
    strategy_id INTEGER PRIMARY KEY REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    token_hash CHAR(64) NOT NULL UNIQUE,
    preferences JSONB NOT NULL,
    expires_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    captured_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS qd_run_public_frames (
    strategy_id INTEGER NOT NULL REFERENCES qd_run_shares(strategy_id) ON DELETE CASCADE,
    captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    payload JSONB NOT NULL,
    PRIMARY KEY (strategy_id, captured_at)
);
