CREATE TABLE IF NOT EXISTS qd_storage_daily (
    day DATE PRIMARY KEY,
    bytes BIGINT NOT NULL,
    stats JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS qd_storage_policy (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    settings JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_by INTEGER,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE qd_strategy_logs ADD COLUMN IF NOT EXISTS repeat_count INTEGER NOT NULL DEFAULT 1;
ALTER TABLE qd_strategy_logs ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMP;
