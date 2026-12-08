-- Additive identities: unresolved or ambiguous records remain visible for review.
CREATE OR REPLACE FUNCTION qd_equity_symbol(m text, s text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
 SELECT CASE WHEN m='HKStock' AND upper(trim(s)) ~ '^(HK\.?)?[0-9]{1,5}(\.HK)?$'
 THEN lpad(regexp_replace(upper(trim(s)),'[^0-9]','','g'),5,'0')
 WHEN m='USStock' AND upper(trim(s)) ~ '^[A-Z0-9]+[-.][A-Z]$'
 THEN replace(upper(trim(s)),'-','.') ELSE upper(trim(s)) END
$$;
CREATE INDEX IF NOT EXISTS idx_equity_asset_symbol ON qd_market_assets(market,qd_equity_symbol(market,symbol));
REINDEX INDEX idx_equity_asset_symbol;
CREATE OR REPLACE FUNCTION qd_equity_asset(m text, s text) RETURNS bigint
LANGUAGE sql STABLE AS $$
 SELECT CASE WHEN count(*)=1 THEN min(id) END FROM qd_market_assets
 WHERE market=m AND qd_equity_symbol(m,symbol)=qd_equity_symbol(m,s)
 AND m IN ('USStock','HKStock','CNStock')
$$;
ALTER TABLE qd_universe_members ADD COLUMN IF NOT EXISTS asset_id bigint REFERENCES qd_market_assets(id);
ALTER TABLE qd_fundamental_snapshots ADD COLUMN IF NOT EXISTS asset_id bigint REFERENCES qd_market_assets(id);
CREATE INDEX IF NOT EXISTS idx_universe_member_asset ON qd_universe_members(asset_id);
CREATE INDEX IF NOT EXISTS idx_fundamental_asset_date ON qd_fundamental_snapshots(asset_id,available_at);
CREATE OR REPLACE FUNCTION qd_link_equity_asset() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 NEW.asset_id := qd_equity_asset(NEW.market,NEW.symbol);
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_universe_equity_asset ON qd_universe_members;
CREATE TRIGGER trg_universe_equity_asset BEFORE INSERT OR UPDATE OF market,symbol ON qd_universe_members
 FOR EACH ROW EXECUTE FUNCTION qd_link_equity_asset();
DROP TRIGGER IF EXISTS trg_fundamental_equity_asset ON qd_fundamental_snapshots;
CREATE TRIGGER trg_fundamental_equity_asset BEFORE INSERT OR UPDATE OF market,symbol ON qd_fundamental_snapshots
 FOR EACH ROW EXECUTE FUNCTION qd_link_equity_asset();
-- Resolve all unique identities in set-based joins. Calling qd_equity_asset
-- once per row caused quadratic work on the free PostgreSQL instance.
WITH unique_assets AS (
 SELECT market, qd_equity_symbol(market,symbol) AS normalized_symbol, MIN(id) AS asset_id
 FROM qd_market_assets
 WHERE market IN ('USStock','HKStock','CNStock')
 GROUP BY market, qd_equity_symbol(market,symbol)
 HAVING COUNT(*)=1
)
UPDATE qd_universe_members m
SET asset_id=a.asset_id
FROM unique_assets a
WHERE m.asset_id IS NULL
 AND m.market=a.market
 AND qd_equity_symbol(m.market,m.symbol)=a.normalized_symbol;
WITH unique_assets AS (
 SELECT market, qd_equity_symbol(market,symbol) AS normalized_symbol, MIN(id) AS asset_id
 FROM qd_market_assets
 WHERE market IN ('USStock','HKStock','CNStock')
 GROUP BY market, qd_equity_symbol(market,symbol)
 HAVING COUNT(*)=1
)
UPDATE qd_fundamental_snapshots f
SET asset_id=a.asset_id
FROM unique_assets a
WHERE f.asset_id IS NULL
 AND f.market=a.market
 AND qd_equity_symbol(f.market,f.symbol)=a.normalized_symbol;

CREATE TABLE IF NOT EXISTS qd_asset_name_observations (
 asset_id bigint NOT NULL REFERENCES qd_market_assets(id), source text NOT NULL,
 name text NOT NULL, locale text NOT NULL, observed_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(asset_id,source,locale,name)
);
INSERT INTO qd_asset_name_observations(asset_id,source,name,locale)
 SELECT DISTINCT m.asset_id,'system_universe',m.name,'zh'
 FROM qd_universe_members m JOIN qd_universes u ON u.id=m.universe_id
 WHERE u.is_system AND m.asset_id IS NOT NULL AND m.name ~ '[一-鿿]'
 ON CONFLICT DO NOTHING;
-- Only unambiguous supplements fill empty names; catalog names remain authoritative.
UPDATE qd_market_assets a SET name_zh=n.name,updated_at=NOW()
 FROM (SELECT asset_id,MIN(name) AS name FROM qd_asset_name_observations
       WHERE locale='zh' GROUP BY asset_id HAVING COUNT(DISTINCT name)=1) n
 WHERE a.id=n.asset_id AND COALESCE(a.name_zh,'')='';
INSERT INTO qd_market_symbol_aliases(market,symbol,alias,is_active,sort_order)
 SELECT a.market,a.symbol,n.name,1,40 FROM qd_asset_name_observations n JOIN qd_market_assets a ON a.id=n.asset_id
 ON CONFLICT(market,symbol,alias) DO NOTHING;

-- Keep source observations when providers revise existing financial records.
CREATE TABLE IF NOT EXISTS qd_fundamental_revisions (
 id bigserial PRIMARY KEY, snapshot_id bigint NOT NULL,
 observed_at timestamptz NOT NULL DEFAULT now(), payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fundamental_revision ON qd_fundamental_revisions(snapshot_id,observed_at);
CREATE OR REPLACE FUNCTION qd_audit_fundamental() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='INSERT' THEN
   INSERT INTO qd_fundamental_revisions(snapshot_id,payload) VALUES(NEW.id,to_jsonb(NEW));
 ELSIF ((to_jsonb(NEW)-ARRAY['ingested_at','asset_id','source_version','metadata_json']) ||
        jsonb_build_object('contract',COALESCE(NEW.metadata_json,'{}'::jsonb)-ARRAY['collectedAt','analysisPayload','dataQuality','identity']))
       IS DISTINCT FROM
       ((to_jsonb(OLD)-ARRAY['ingested_at','asset_id','source_version','metadata_json']) ||
        jsonb_build_object('contract',COALESCE(OLD.metadata_json,'{}'::jsonb)-ARRAY['collectedAt','analysisPayload','dataQuality','identity'])) THEN
   IF NOT EXISTS(SELECT 1 FROM qd_fundamental_revisions WHERE snapshot_id=OLD.id) THEN
     INSERT INTO qd_fundamental_revisions(snapshot_id,observed_at,payload) VALUES(OLD.id,OLD.ingested_at,to_jsonb(OLD));
   END IF;
   INSERT INTO qd_fundamental_revisions(snapshot_id,payload) VALUES(NEW.id,to_jsonb(NEW));
 END IF;
 RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_fundamental_revision ON qd_fundamental_snapshots;
CREATE TRIGGER trg_fundamental_revision AFTER INSERT OR UPDATE ON qd_fundamental_snapshots
 FOR EACH ROW EXECUTE FUNCTION qd_audit_fundamental();

ALTER TABLE qd_fundamental_sync_jobs ALTER COLUMN universe_id DROP NOT NULL;
ALTER TABLE qd_fundamental_sync_schedules ALTER COLUMN universe_id DROP NOT NULL;
ALTER TABLE qd_fundamental_sync_jobs ADD COLUMN IF NOT EXISTS scope_market text;
ALTER TABLE qd_fundamental_sync_schedules ADD COLUMN IF NOT EXISTS scope_market text;
CREATE UNIQUE INDEX IF NOT EXISTS idx_fundamental_market_active ON qd_fundamental_sync_jobs(scope_market)
 WHERE scope_market IS NOT NULL AND status IN ('queued','running');
CREATE UNIQUE INDEX IF NOT EXISTS idx_fundamental_market_schedule ON qd_fundamental_sync_schedules(scope_market);
-- Enable market schedules explicitly; do not silently expand a former pool job.
UPDATE qd_fundamental_sync_schedules SET enabled=false WHERE universe_id IS NOT NULL AND enabled;

-- Compact rows share an explicit stream identity. Raw/action and adjusted feeds never mix.
CREATE TABLE IF NOT EXISTS qd_market_provider_gates(provider text PRIMARY KEY,next_at timestamptz NOT NULL);
CREATE INDEX IF NOT EXISTS idx_fundamental_normalized ON qd_fundamental_snapshots(market,qd_equity_symbol(market,symbol),available_at);
REINDEX INDEX idx_fundamental_normalized;
CREATE INDEX IF NOT EXISTS idx_fundamental_revision_sequence ON qd_fundamental_revisions(snapshot_id,id);

CREATE OR REPLACE FUNCTION qd_reconcile_equity_identity() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 IF NOT pg_try_advisory_xact_lock(61920261205) THEN RETURN; END IF;
 WITH unique_assets AS (
  SELECT market, qd_equity_symbol(market,symbol) AS normalized_symbol, MIN(id) AS asset_id
  FROM qd_market_assets
  WHERE market IN ('USStock','HKStock','CNStock')
  GROUP BY market, qd_equity_symbol(market,symbol)
  HAVING COUNT(*)=1
 )
 UPDATE qd_universe_members m
 SET asset_id=a.asset_id
 FROM unique_assets a
 WHERE m.asset_id IS NULL AND m.market=a.market
  AND qd_equity_symbol(m.market,m.symbol)=a.normalized_symbol;
 WITH unique_assets AS (
  SELECT market, qd_equity_symbol(market,symbol) AS normalized_symbol, MIN(id) AS asset_id
  FROM qd_market_assets
  WHERE market IN ('USStock','HKStock','CNStock')
  GROUP BY market, qd_equity_symbol(market,symbol)
  HAVING COUNT(*)=1
 )
 UPDATE qd_fundamental_snapshots f
 SET asset_id=a.asset_id
 FROM unique_assets a
 WHERE f.asset_id IS NULL AND f.market=a.market
  AND qd_equity_symbol(f.market,f.symbol)=a.normalized_symbol;
 INSERT INTO qd_asset_name_observations(asset_id,source,name,locale)
 SELECT DISTINCT m.asset_id,'system_universe',m.name,'zh'
 FROM qd_universe_members m JOIN qd_universes u ON u.id=m.universe_id
 WHERE u.is_system AND m.asset_id IS NOT NULL AND m.name ~ '[一-鿿]'
 ON CONFLICT DO NOTHING;
 UPDATE qd_market_assets a SET name_zh=n.name,updated_at=NOW()
 FROM (SELECT asset_id,MIN(name) AS name FROM qd_asset_name_observations
       WHERE locale='zh' GROUP BY asset_id HAVING COUNT(DISTINCT name)=1) n
 WHERE a.id=n.asset_id AND COALESCE(a.name_zh,'')='';
 INSERT INTO qd_market_symbol_aliases(market,symbol,alias,is_active,sort_order)
 SELECT a.market,a.symbol,n.name,1,40 FROM qd_asset_name_observations n JOIN qd_market_assets a ON a.id=n.asset_id
 ON CONFLICT(market,symbol,alias) DO NOTHING;
END $$;
SELECT qd_reconcile_equity_identity();
