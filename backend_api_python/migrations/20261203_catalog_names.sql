-- Keep language-specific display names separate from exchange specifications.
ALTER TABLE qd_market_assets ADD COLUMN IF NOT EXISTS name_zh TEXT NOT NULL DEFAULT '';
ALTER TABLE qd_market_assets ADD COLUMN IF NOT EXISTS name_en TEXT NOT NULL DEFAULT '';

INSERT INTO qd_market_symbol_aliases (market, symbol, alias, is_active, sort_order)
SELECT DISTINCT market, symbol, name, 1, 0
FROM (
  SELECT market, symbol, name FROM qd_market_symbols
  UNION SELECT market, symbol, name FROM qd_market_assets
) names
WHERE TRIM(COALESCE(name, '')) <> '' AND UPPER(name) <> UPPER(symbol)
ON CONFLICT (market, symbol, alias) DO NOTHING;

UPDATE qd_market_assets a SET name_zh = source.alias
FROM (
  SELECT DISTINCT ON (market, symbol) market, symbol, alias
  FROM qd_market_symbol_aliases
  WHERE is_active = 1 AND alias ~ '[一-鿿㐀-䶿]'
  ORDER BY market, symbol, LENGTH(alias) DESC, sort_order DESC, id
) source
WHERE a.market = source.market AND a.symbol = source.symbol AND a.name_zh = '';

UPDATE qd_market_assets a SET name_en = source.name
FROM (
  SELECT DISTINCT ON (asset_id) asset_id, name
  FROM qd_market_symbols
  WHERE is_active = 1 AND name ~ '[A-Za-z]' AND name !~ '[一-鿿㐀-䶿]'
  ORDER BY asset_id, (exchange <> '') DESC, metadata_updated_at DESC NULLS LAST, id
) source
WHERE a.id = source.asset_id AND a.name_en = '';

CREATE OR REPLACE FUNCTION qd_preserve_market_names() RETURNS TRIGGER
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'UPDATE' AND OLD.name <> '' AND UPPER(OLD.name) <> UPPER(OLD.symbol) THEN
    INSERT INTO qd_market_symbol_aliases (market, symbol, alias, is_active, sort_order)
    VALUES (OLD.market, OLD.symbol, OLD.name, 1, 0)
    ON CONFLICT (market, symbol, alias) DO NOTHING;
    IF OLD.asset_id = NEW.asset_id AND OLD.name ~ '[一-鿿㐀-䶿]' THEN
      UPDATE qd_market_assets SET name_zh = OLD.name WHERE id = NEW.asset_id AND name_zh = '';
    END IF;
  END IF;
  IF NEW.name <> '' AND UPPER(NEW.name) <> UPPER(NEW.symbol) THEN
    INSERT INTO qd_market_symbol_aliases (market, symbol, alias, is_active, sort_order)
    VALUES (NEW.market, NEW.symbol, NEW.name, 1, 0)
    ON CONFLICT (market, symbol, alias) DO NOTHING;
    IF NEW.name ~ '[一-鿿㐀-䶿]' THEN
      UPDATE qd_market_assets SET name_zh = NEW.name
      WHERE id = NEW.asset_id AND (name_zh = '' OR NEW.exchange <> '');
    ELSIF NEW.name ~ '[A-Za-z]' THEN
      UPDATE qd_market_assets SET name_en = NEW.name
      WHERE id = NEW.asset_id AND (name_en = '' OR NEW.exchange <> '');
    END IF;
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_market_symbols_names ON qd_market_symbols;
CREATE TRIGGER trg_market_symbols_names
AFTER INSERT OR UPDATE OF market, symbol, name, asset_class, product_type,
  underlying_market, underlying_symbol ON qd_market_symbols
FOR EACH ROW EXECUTE FUNCTION qd_preserve_market_names();
