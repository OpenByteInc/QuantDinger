-- Keep chronological statement reads indexed independently of settlement state.
CREATE INDEX IF NOT EXISTS ix_ai_meter_statement_time
    ON qd_ai_meter_attempts(created_at DESC, id DESC);
