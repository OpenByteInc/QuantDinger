CREATE TABLE IF NOT EXISTS qd_run_public_blocks (
    strategy_id INTEGER NOT NULL REFERENCES qd_run_shares(strategy_id) ON DELETE CASCADE,
    digest TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (strategy_id, digest)
);
