-- Widen qd_strategy_trades.fill_source so values such as
-- 'private_websocket_native_protection' (35 chars) do not fail with
-- StringDataRightTruncation on PostgreSQL.
ALTER TABLE qd_strategy_trades
    ALTER COLUMN fill_source TYPE VARCHAR(64);
