CREATE TABLE IF NOT EXISTS qd_copilot_research_tasks (
    id VARCHAR(32) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id),
    request_key VARCHAR(80) NOT NULL,
    request JSONB NOT NULL,
    state JSONB NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'queued',
    cancelled BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(user_id, request_key)
);
CREATE INDEX IF NOT EXISTS ix_copilot_tasks_user ON qd_copilot_research_tasks(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_copilot_tasks_pending ON qd_copilot_research_tasks(status, updated_at);
