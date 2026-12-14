CREATE TABLE IF NOT EXISTS qd_asset_books (
    user_id INTEGER PRIMARY KEY REFERENCES qd_users(id) ON DELETE CASCADE,
    version BIGINT NOT NULL DEFAULT 0,
    config JSONB NOT NULL DEFAULT '{}',
    snapshot JSONB NOT NULL DEFAULT '{}',
    next_refresh BIGINT NOT NULL DEFAULT 0,
    lease BIGINT NOT NULL DEFAULT 0,
    last_report VARCHAR(10) NOT NULL DEFAULT '',
    report JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_asset_books_due ON qd_asset_books(next_refresh);

CREATE TABLE IF NOT EXISTS qd_asset_history (
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL,
    bucket BIGINT NOT NULL,
    observed BIGINT NOT NULL,
    totals JSONB NOT NULL,
    PRIMARY KEY(user_id, epoch, bucket)
);

CREATE TABLE IF NOT EXISTS qd_asset_events (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL,
    recorded BIGINT NOT NULL,
    details JSONB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_asset_events_owner ON qd_asset_events(user_id, epoch, id);
