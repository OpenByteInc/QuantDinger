-- Add and widen qd_strategy_trades.fill_source so values such as
-- 'private_websocket_native_protection' (35 chars) do not fail with
-- StringDataRightTruncation on PostgreSQL.
ALTER TABLE qd_strategy_trades
    ADD COLUMN IF NOT EXISTS fill_source VARCHAR(64) DEFAULT '';

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'qd_strategy_trades'
          AND column_name = 'fill_source'
          AND character_maximum_length IS NOT NULL
          AND character_maximum_length < 64
    ) THEN
        ALTER TABLE qd_strategy_trades
            ALTER COLUMN fill_source TYPE VARCHAR(64);
    END IF;
END $$;

ALTER TABLE qd_strategy_trades
    ADD COLUMN IF NOT EXISTS credential_id INTEGER DEFAULT 0;
ALTER TABLE qd_strategy_trades
    ADD COLUMN IF NOT EXISTS exchange_fill_id VARCHAR(160) NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_strategy_trades_exchange_fill
    ON qd_strategy_trades(strategy_id, credential_id, exchange_fill_id)
    WHERE exchange_fill_id <> '';
