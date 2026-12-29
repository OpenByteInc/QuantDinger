"""Opt-in PostgreSQL migration and end-to-end catalog regression checks."""

from contextlib import contextmanager
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.services.market import assets, instrument_catalog, names, watchlist
from app.services import symbol_master_sync
from app.utils.db_postgres import PostgresCursor

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def catalog(monkeypatch):
    dsn = os.getenv('TEST_CATALOG_NAMES_DSN')
    if not dsn:
        pytest.skip('Set TEST_CATALOG_NAMES_DSN to an isolated PostgreSQL test database')
    import psycopg2
    from psycopg2.extras import RealDictCursor
    raw = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    schema = 'catalog_names_test_' + uuid4().hex
    init = (ROOT / 'migrations/init.sql').read_text(encoding='utf-8')
    migration = (ROOT / 'migrations/20261203_catalog_names.sql').read_text(encoding='utf-8')
    try:
        with raw.cursor() as cur:
            cur.execute(f'CREATE SCHEMA {schema}; SET search_path TO {schema}, pg_catalog;')
            for table in ('qd_market_assets', 'qd_market_symbols', 'qd_market_symbol_aliases'):
                start = init.index(f'CREATE TABLE IF NOT EXISTS {table} (')
                end = init.index('\n);', start) + 3
                cur.execute(init[start:end].replace('CREATE TABLE IF NOT EXISTS', 'CREATE TEMP TABLE'))
            cur.execute('ALTER TABLE qd_market_assets DROP COLUMN name_zh, DROP COLUMN name_en')
            cur.execute('''ALTER TABLE qd_market_symbols ADD COLUMN board_lot integer;
                ALTER TABLE qd_market_symbols ADD COLUMN rules_as_of date;
                ALTER TABLE qd_market_symbols ADD COLUMN rules_source text;
                CREATE TEMP TABLE qd_watchlist (id serial, user_id integer, asset_id bigint,
                    created_at timestamptz DEFAULT NOW(), updated_at timestamptz DEFAULT NOW(), UNIQUE(user_id, asset_id));''')
            logical = (ROOT / 'migrations/20261105_logical_market_assets.sql').read_text(encoding='utf-8')
            cur.execute(logical[:logical.index('CREATE TABLE IF NOT EXISTS')])
            start = init.index('CREATE OR REPLACE FUNCTION qd_assign_market_asset()')
            end = init.index('FOR EACH ROW EXECUTE FUNCTION qd_assign_market_asset();', start)
            cur.execute(init[start:end] + 'FOR EACH ROW EXECUTE FUNCTION qd_assign_market_asset();')
            cur.execute("""INSERT INTO qd_market_symbols (market, symbol, name, exchange, currency, board_lot, rules_as_of)
                VALUES ('HKStock', '00700', '腾讯控股', 'HKEX', 'HKD', 100, CURRENT_DATE)""")
            cur.execute(migration)
            cur.execute('''CREATE TEMP TABLE qd_asset_name_observations (
                asset_id bigint,source text,name text,locale text,
                observed_at timestamptz DEFAULT NOW(),PRIMARY KEY(asset_id,source,locale,name))''')
        raw.commit()
        wrapped = SimpleNamespace(cursor=lambda: PostgresCursor(raw.cursor()), commit=raw.commit)

        @contextmanager
        def connection():
            yield wrapped
        for module in (assets, names, instrument_catalog, watchlist, symbol_master_sync):
            monkeypatch.setattr(module, 'get_db_connection', connection)
        yield raw, migration
    finally:
        raw.rollback()
        with raw.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        raw.commit()
        raw.close()


def test_sync_preserves_language_names_watchlist_and_rules(catalog):
    raw, migration = catalog
    asset_id = assets.search_market_assets(market='HKStock', keyword='腾讯')[0]['asset_id']
    assert watchlist.add_watchlist_item(71, asset_id=asset_id)[0]
    symbol_master_sync.upsert_symbol_master([
        symbol_master_sync.SymbolMasterRow('HKStock', '00700', 'TENCENT', 'HKEX', 'HKD', board_lot=100),
    ])
    with raw.cursor() as cur:
        cur.execute(migration)
    for keyword in ['腾讯', '騰訊', 'TENCENT', '00700', '700.HK', 'HK00700']:
        found = assets.search_market_assets(market='HKStock', keyword=keyword)
        assert len(found) == 1 and found[0]['asset_id'] == asset_id
        specs = instrument_catalog.list_instrument_catalog('HKStock', keyword)['items']
        assert len(specs) == 1 and specs[0]['board_lot'] == 100
    saved = watchlist.list_watchlist(71)
    assert len(saved) == 1 and saved[0]['asset_id'] == asset_id
    assert watchlist.list_watchlist(72) == []
    assert names.localize_names(saved, 'zh-TW')[0]['name'] == '騰訊控股'
    assert names.localize_names(saved, 'en-US')[0]['name'] == 'TENCENT'


def test_empty_exchange_cannot_replace_official_english_name(catalog):
    symbol_master_sync.upsert_symbol_master([
        symbol_master_sync.SymbolMasterRow('HKStock', '00700', 'TENCENT', 'HKEX'),
        symbol_master_sync.SymbolMasterRow('HKStock', '00700', 'Legacy Tencent', ''),
    ])
    found = assets.search_market_assets(market='HKStock', keyword='Legacy Tencent')
    assert len(found) == 1
    assert names.localize_names(found, 'en-US')[0]['name'] == 'TENCENT'


def test_chinese_enrichment_updates_existing_only(catalog):
    count = names.persist_chinese_names([
        symbol_master_sync.SymbolMasterRow('HKStock', '00700', '騰訊控股'),
        symbol_master_sync.SymbolMasterRow('HKStock', '09999', '不存在的标的'),
        symbol_master_sync.SymbolMasterRow('HKStock', '00700', 'TENCENT'),
    ])
    assert count == 1
    assert assets.search_market_assets(market='HKStock', keyword='09999') == []
    assert names.localize_names(assets.search_market_assets(market='HKStock', keyword='00700'), 'zh-CN')[0]['name'] == '腾讯控股'


def test_upgrade_recovers_alias_and_keeps_disabled_alias_disabled(catalog):
    raw, migration = catalog
    with raw.cursor() as cur:
        cur.execute("""INSERT INTO qd_market_symbols (market, symbol, name, exchange)
            VALUES ('USStock', 'AAPL', 'Apple Inc.', 'NASDAQ');
            INSERT INTO qd_market_symbol_aliases (market, symbol, alias, is_active, sort_order)
            VALUES ('USStock', 'AAPL', '苹果', 1, 100), ('USStock', 'AAPL', 'Apple Inc.', 0, 0)
            ON CONFLICT (market, symbol, alias) DO UPDATE SET is_active = EXCLUDED.is_active;""")
        cur.execute(migration)
        cur.execute(migration)
        cur.execute("SELECT is_active FROM qd_market_symbol_aliases WHERE market='USStock' AND symbol='AAPL' AND alias='Apple Inc.'")
        assert cur.fetchone()['is_active'] == 0
    found = assets.search_market_assets(market='USStock', keyword='蘋果')
    assert len(found) == 1
    assert names.localize_names(found, 'zh-TW')[0]['name'] == '蘋果'


def test_futures_catalog_filters_expiry_before_pagination(catalog):
    raw, _ = catalog
    with raw.cursor() as cur:
        cur.execute("""INSERT INTO qd_market_symbols (market, symbol, exchange, product_type, product_meta) VALUES
            ('Futures', 'ABC', 'TEST', 'futures', '{}'),
            ('Futures', 'ABC01', 'TEST', 'futures', '{"expiry":"20000101"}'),
            ('Futures', 'ABC02', 'TEST', 'futures', '{"expiry":"20990101"}')""")
    first, second = [instrument_catalog.list_instrument_catalog('Futures', 'ABC', page=page, page_size=1)
                     for page in (1, 2)]
    assert first['total'] == second['total'] == 2
    assert [(row['symbol'], row['expired']) for page in (first, second) for row in page['items']] == [
        ('ABC01', True), ('ABC02', False),
    ]


def test_catalog_pagination_and_aliases_do_not_duplicate_rows(catalog):
    raw, _ = catalog
    with raw.cursor() as cur:
        cur.execute("""INSERT INTO qd_market_symbol_aliases (market,symbol,alias) VALUES
            ('HKStock','00700','腾讯'), ('HKStock','00700','腾讯集团')""")
    result = instrument_catalog.list_instrument_catalog('HKStock', '腾讯', page_size=1)
    assert result['total'] == 1 and len(result['items']) == 1
    assert instrument_catalog.list_instrument_catalog('HKStock', '腾讯', page=2, page_size=1)['items'] == []
