-- Manual drag-and-drop ordering for the logical-asset watchlist.
ALTER TABLE qd_watchlist ADD COLUMN IF NOT EXISTS sort_order INTEGER;

CREATE INDEX IF NOT EXISTS idx_watchlist_user_sort ON qd_watchlist(user_id, sort_order);
