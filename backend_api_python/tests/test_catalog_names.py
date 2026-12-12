"""Search aliases and localize API responses without changing saved identities."""

from contextlib import contextmanager
import sqlite3

import pytest
from flask import Flask

from app.services.market import assets, names


@pytest.fixture
def catalog(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.row_factory = lambda cur, row: dict(zip([col[0] for col in cur.description], row))
    db.executescript('''
        CREATE TABLE qd_market_assets (
            id INTEGER, asset_key TEXT, market TEXT, symbol TEXT, name TEXT,
            asset_class TEXT, product_type TEXT, underlying_market TEXT,
            underlying_symbol TEXT, is_active INTEGER, name_zh TEXT, name_en TEXT
        );
        CREATE TABLE qd_market_symbols (
            asset_id INTEGER, exchange TEXT, market_type TEXT, instrument_id TEXT,
            settle_currency TEXT, product_type TEXT, api_family TEXT, product_meta TEXT, is_active INTEGER
        );
        CREATE TABLE qd_market_symbol_aliases (market TEXT, symbol TEXT, alias TEXT, is_active INTEGER);
    ''')
    for identity, market, symbol, english, chinese in [
        (1, 'HKStock', '00700', 'TENCENT', '腾讯控股'),
        (2, 'USStock', 'AAPL', 'Apple Inc.', '苹果'),
        (3, 'HKStock', '07000', 'Other', ''),
    ]:
        db.execute('INSERT INTO qd_market_assets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                   (identity, str(identity), market, symbol, english, 'equity', market.lower(), '', '', 1, chinese, english))
        db.execute('INSERT INTO qd_market_symbols VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                   (identity, 'HKEX', 'spot', '', 'HKD', market.lower(), 'spot', '{}', 1))
        db.execute('INSERT INTO qd_market_symbol_aliases VALUES (?, ?, ?, 1)', (market, symbol, chinese))
    db.execute("INSERT INTO qd_market_symbol_aliases VALUES ('HKStock', '07000', '腾讯', 0)")

    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(assets, 'get_db_connection', connection)
    monkeypatch.setattr(names, 'get_db_connection', connection)
    yield db
    db.close()


@pytest.mark.parametrize('keyword', ['腾讯', '騰訊', '腾讯控股', 'TENCENT', '00700', '700.HK'])
def test_names_and_codes_resolve_to_same_asset(catalog, keyword):
    rows = assets.search_market_assets(market='HKStock', keyword=keyword)
    assert [(row['asset_id'], row['symbol']) for row in rows] == [(1, '00700')]


def test_us_asset_search_checks_dotted_symbols_and_alias_scope_before_limiting(catalog):
    for identity, symbol, venue in [(10, 'GTC.V', ''), (11, 'MKC.V', 'NYSE'), (12, '1310', '')]:
        catalog.execute("INSERT INTO qd_market_assets VALUES (?, ?, 'USStock', ?, 'Review', 'equity', 'stock', '', '', 1, '', '')",
                        (identity, str(identity), symbol))
        catalog.execute("INSERT INTO qd_market_symbols VALUES (?, ?, 'spot', '', 'USD', 'stock', 'spot', '{}', 1)",
                        (identity, venue))
    catalog.execute("INSERT INTO qd_market_symbol_aliases VALUES ('HKStock', 'MKC.V', 'HK-only', 1)")
    assert not assets.search_market_assets(market='USStock', keyword='HK-only')
    rows = assets.search_market_assets(market='USStock', keyword='Review', limit=1)
    assert [row['symbol'] for row in rows] == ['MKC.V']


def test_search_keeps_market_activity_and_literal_wildcards(catalog):
    assert assets.search_market_assets(market='HKStock', keyword='苹果') == []
    assert assets.search_market_assets(market='USStock', keyword='蘋果')[0]['asset_id'] == 2
    assert assets.search_market_assets(market='HKStock', keyword='%') == []
    assert assets.search_market_assets(market='HKStock', keyword='_') == []
    catalog.execute('UPDATE qd_market_symbols SET is_active = 0 WHERE asset_id = 1')
    assert assets.search_market_assets(market='HKStock', keyword='腾讯') == []


@pytest.mark.parametrize('language,expected', [('zh-CN', '腾讯控股'), ('zh-TW', '騰訊控股'), ('en-US', 'TENCENT')])
def test_request_language_changes_name_only(catalog, language, expected):
    original = {'asset_id': 1, 'symbol': '00700', 'name': 'TENCENT'}
    with Flask(__name__).test_request_context('/', headers={'X-App-Lang': language}):
        row = names.request_localized_names([original])[0]
    assert row == {**original, 'name': expected, 'name_original': 'TENCENT'}
    assert original['name'] == 'TENCENT'


def test_missing_translation_uses_source_and_keeps_watchlist_id(catalog):
    row = names.localize_names([{'id': 900, 'asset_id': 3, 'name': 'Other'}], 'zh-CN')[0]
    assert row['name'] == 'Other' and row['id'] == 900 and row['asset_id'] == 3


def test_optional_name_feed_failure_does_not_fail_rules_sync(monkeypatch):
    from app.services import symbol_master_sync as sync
    monkeypatch.setitem(sync.FETCHERS, 'HKStock', lambda: ['official rule'])
    monkeypatch.setattr(sync, 'upsert_symbol_master', lambda rows: len(rows))
    monkeypatch.setattr(sync, 'fetch_hk_stock_symbols_akshare', lambda: (_ for _ in ()).throw(TimeoutError()))
    result = sync.sync_symbol_master(['HKStock'])['HKStock']
    assert result['ok'] and result['upserted'] == 1
    assert result['localized_names_error'] == 'TimeoutError'
