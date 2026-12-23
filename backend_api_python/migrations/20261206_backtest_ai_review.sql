CREATE TABLE IF NOT EXISTS qd_backtest_ai_reviews (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    comparison_run_id INTEGER NOT NULL DEFAULT 0,
    report_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_backtest_ai_review_owner
    ON qd_backtest_ai_reviews (user_id, run_id, comparison_run_id, id DESC);
