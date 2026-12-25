ALTER TABLE qd_run_shares
    ADD COLUMN IF NOT EXISTS encrypted_token TEXT,
    ADD COLUMN IF NOT EXISTS alias_hash CHAR(64),
    ADD COLUMN IF NOT EXISTS referral_code VARCHAR(35) NOT NULL DEFAULT ('rs_' || replace(gen_random_uuid()::text, '-', ''));
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_share_alias ON qd_run_shares(alias_hash) WHERE alias_hash IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_run_share_referral ON qd_run_shares(referral_code);
