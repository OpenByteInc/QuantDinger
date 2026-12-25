CREATE TABLE IF NOT EXISTS qd_external_position_adjustments (
    position_id BIGINT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    strategy_id INTEGER NOT NULL REFERENCES qd_strategies_trading(id) ON DELETE CASCADE,
    strategy_run_id INTEGER NOT NULL,
    credential_id INTEGER NOT NULL,
    exchange_id VARCHAR(50) NOT NULL,
    market_type VARCHAR(20) NOT NULL,
    symbol VARCHAR(50) NOT NULL,
    side VARCHAR(10) NOT NULL,
    quantity DECIMAL(20,8) NOT NULL CHECK (quantity > 0),
    entry_price DECIMAL(20,8) NOT NULL,
    remaining_qty DECIMAL(20,8) NOT NULL CHECK (remaining_qty >= 0),
    through_trade_id BIGINT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_external_adjustment_leg
    ON qd_external_position_adjustments(strategy_id, symbol, side, through_trade_id);
