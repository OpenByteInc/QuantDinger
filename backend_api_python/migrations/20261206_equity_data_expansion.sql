ALTER TABLE qd_fundamental_sync_schedules ADD COLUMN IF NOT EXISTS include_new boolean NOT NULL DEFAULT false;
ALTER TABLE qd_market_provider_gates ADD COLUMN IF NOT EXISTS lease_token text;
ALTER TABLE qd_market_provider_gates ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE qd_fundamental_snapshots
 ADD COLUMN IF NOT EXISTS total_assets double precision,
 ADD COLUMN IF NOT EXISTS total_liabilities double precision,
 ADD COLUMN IF NOT EXISTS current_assets double precision,
 ADD COLUMN IF NOT EXISTS current_liabilities double precision,
 ADD COLUMN IF NOT EXISTS cash_and_equivalents double precision,
 ADD COLUMN IF NOT EXISTS inventory double precision,
 ADD COLUMN IF NOT EXISTS gross_profit double precision,
 ADD COLUMN IF NOT EXISTS operating_income double precision,
 ADD COLUMN IF NOT EXISTS operating_cash_flow double precision,
 ADD COLUMN IF NOT EXISTS capital_expenditure double precision,
 ADD COLUMN IF NOT EXISTS ebitda double precision,
 ADD COLUMN IF NOT EXISTS earnings_per_share double precision;
