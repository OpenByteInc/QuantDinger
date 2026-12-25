CREATE TABLE IF NOT EXISTS qd_ai_investment_cycles (
    strategy_id INTEGER PRIMARY KEY REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    run_id BIGINT NOT NULL,
    cycle_id VARCHAR(32) NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    state VARCHAR(12) NOT NULL,
    observation JSONB NOT NULL,
    decision JSONB
);
