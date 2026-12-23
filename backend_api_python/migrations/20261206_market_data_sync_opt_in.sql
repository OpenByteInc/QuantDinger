-- Market-wide persistence is opt-in. One-off sync requests no longer create
-- recurring work, and schedules created before this policy are paused safely.
UPDATE qd_fundamental_sync_schedules
SET enabled = false
WHERE enabled AND scope_market IS NOT NULL;
