"""Read-model instrument labels must not change trading identity or ledger values."""

from contextlib import contextmanager
from copy import deepcopy
import sqlite3

from flask import Flask
import pytest

from app.services.market import record_names


@pytest.fixture
def catalog(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.row_factory = lambda cur, row: dict(zip([col[0] for col in cur.description], row))
    db.execute('CREATE TABLE qd_market_assets (id INTEGER, market TEXT, symbol TEXT, name TEXT, name_zh TEXT, name_en TEXT, is_active INTEGER)')
    db.executemany('INSERT INTO qd_market_assets VALUES (?, ?, ?, ?, ?, ?, ?)', [
        (1, 'HKStock', '00700', 'TENCENT', '腾讯控股', 'TENCENT', 1),
        (2, 'USStock', 'AAPL', 'Apple Inc.', '', 'Apple Inc.', 1),
        (3, 'HKStock', '00700', 'Old name', '', '', 0),
        (4, 'USStock', 'OLD', 'Delisted Co.', '', '', 0),
    ])
    queries = []
    db.set_trace_callback(queries.append)

    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(record_names, 'get_db_connection', connection)
    yield queries
    db.close()


@pytest.mark.parametrize('language,name', [('zh-CN', '腾讯控股'), ('zh-TW', '騰訊控股'), ('en-US', 'TENCENT')])
def test_localized_names_exact_keys_and_grouped_children(catalog, language, name):
    rows = [{'symbol': '700.HK', 'size': 100, 'entry_price': 400},
            {'symbol': 'HKStock:00700', 'amount': 50, 'children': [{'symbol': '00700', 'amount': 50}]},
            {'symbol': '07000.HK'}, {'symbol': 'USStock:AAPL'}, {'type': 'bad_debt', 'symbol': '00700'}]
    original = deepcopy(rows)
    with Flask(__name__).test_request_context('/', headers={'X-App-Lang': language}):
        record_names.enrich_record_names(rows, {'market_category': 'HKStock'})
    assert rows[0]['symbol_name'] == rows[1]['symbol_name'] == rows[1]['children'][0]['symbol_name'] == name
    assert rows[3]['symbol_name'] == 'Apple Inc.'
    assert 'symbol_name' not in rows[2] and 'symbol_name' not in rows[4]
    for row in [*rows, *rows[1]['children']]:
        row.pop('symbol_name', None)
    assert rows == original
    assert len([q for q in catalog if q.startswith('SELECT')]) == 2


def test_us_strategy_spot_and_historical_catalog_fallback(catalog):
    rows = [{'symbol': 'AAPL', 'market_type': 'spot'}, {'symbol': 'OLD'}, {'symbol': 'UNKNOWN'}]
    with Flask(__name__).test_request_context('/', headers={'X-App-Lang': 'zh-CN'}):
        record_names.enrich_record_names(rows, {'market_category': 'USStock'})
    assert rows[0]['symbol_name'] == 'Apple Inc.'
    assert rows[1]['symbol_name'] == 'Delisted Co.'
    assert 'symbol_name' not in rows[2]


@pytest.mark.parametrize('row,strategy', [
    ({'symbol': 'AAPL'}, {'market_category': 'Crypto'}),
    ({'symbol': 'Crypto:AAPL/USDT'}, {'market_category': 'USStock'}),
    ({'symbol': 'AAPL/USDT'}, {'market_category': 'USStock'}),
    ({'symbol': 'Futures:AAPL'}, {}),
    ({'symbol': 'AAPL', 'market_type': 'swap'}, {'market_category': 'USStock'}),
    ({'symbol': 'AAPL'}, {}),
])
def test_no_equity_name_for_ambiguous_or_other_products(catalog, row, strategy):
    with Flask(__name__).test_request_context('/'):
        record_names.enrich_record_names([row], strategy)
    assert 'symbol_name' not in row
    assert catalog == []


def test_catalog_failure_does_not_hide_positions(monkeypatch):
    def unavailable():
        raise RuntimeError('catalog unavailable')
    monkeypatch.setattr(record_names, 'get_db_connection', unavailable)
    rows = [{'symbol': '00700.HK', 'size': 100, 'unrealized_pnl': -10}]
    original = deepcopy(rows)
    with Flask(__name__).test_request_context('/'):
        assert record_names.enrich_record_names(rows, {}) == original


def test_backtest_names_cover_history_details_without_changing_evidence(catalog):
    result = {
        'closedTrades': [{'symbol': 'USStock:AAPL', 'profit': -10}],
        'executions': [{'symbol': 'USStock:AAPL', 'quantity': 2}],
        'holdingSnapshots': [{'positions': {'HKStock:00700::long': {'quantity': 100}}}],
        'reviewCandles': {'USStock:OLD': [], 'Crypto:AAPL/USDT': []},
        'orderLedger': [{'symbol': 'USStock:UNKNOWN', 'status': 'rejected'}],
    }
    original = deepcopy(result)
    with Flask(__name__).test_request_context('/', headers={'X-App-Lang': 'zh-CN'}):
        enriched = record_names.enrich_backtest_names(result)
    assert enriched['symbolNames'] == {
        'USStock:AAPL': 'Apple Inc.', 'HKStock:00700': '腾讯控股',
        'HKStock:00700::long': '腾讯控股', 'USStock:OLD': 'Delisted Co.'}
    assert result == original
    assert {key: value for key, value in enriched.items() if key != 'symbolNames'} == original
    assert len([q for q in catalog if q.startswith('SELECT')]) == 2


def test_backtest_job_and_history_attach_names_at_read_time(catalog, monkeypatch):
    import inspect
    from flask import g
    from types import SimpleNamespace
    from app.routes import backtest_center
    result = {'trades': [{'symbol': 'USStock:AAPL', 'profit': 12}]}
    app = Flask(__name__)
    monkeypatch.setattr(backtest_center, 'get_strategy_backtest_repository', lambda: SimpleNamespace(
        get_run=lambda **kwargs: {'id': 1, 'result': result}))
    with app.test_request_context('/?runId=1'):
        g.user_id = 42
        job = backtest_center._public_backtest_job({'kind': 'backtest', 'result': result})
        history = inspect.unwrap(backtest_center.get_strategy_backtest)().get_json()
    assert job['result']['symbolNames'] == history['data']['result']['symbolNames'] == {'USStock:AAPL': 'Apple Inc.'}
    assert 'symbolNames' not in result


def test_missing_backtest_or_unavailable_catalog_keeps_result(monkeypatch):
    def unavailable():
        raise RuntimeError('catalog unavailable')
    monkeypatch.setattr(record_names, 'get_db_connection', unavailable)
    result = {'trades': [{'symbol': 'USStock:AAPL', 'profit': -5}]}
    with Flask(__name__).test_request_context('/'):
        assert record_names.enrich_backtest_names(None) is None
        enriched = record_names.enrich_backtest_names(result)
    assert enriched == {**result, 'symbolNames': {}}


def test_trade_payload_enriches_only_visible_rows(catalog):
    from app.routes.strategy_ledger_routes import _trade_payload
    with Flask(__name__).test_request_context('/?page=1&page_size=1'):
        payload = _trade_payload([{'symbol': 'AAPL', 'type': 'open_long'}, {'symbol': 'OLD'}],
                                 leverage=1, market_type='spot', strategy={'market_category': 'USStock'})
    assert payload['total'] == 2
    assert payload['items'][0]['symbol_name'] == 'Apple Inc.'
    assert not any("'OLD'" in query for query in catalog)


def test_position_route_returns_name_without_changing_position(catalog, monkeypatch):
    import inspect
    from types import SimpleNamespace
    from flask import g
    from app.routes import strategy_positions_routes as routes
    from app.services import virtual_trading
    from app.services.live_trading import records

    strategy = {'market_category': 'USStock', 'execution_mode': 'signal', 'market_type': 'spot'}
    monkeypatch.setattr(routes, 'get_strategy_service', lambda: SimpleNamespace(get_strategy=lambda *a, **kw: strategy))
    monkeypatch.setattr(virtual_trading, 'list_virtual_positions', lambda _: [
        {'symbol': 'AAPL', 'size': 10, 'side': 'long', 'entry_price': 100, 'current_price': 101}])
    monkeypatch.setattr(records, 'strategy_allowed_symbols', lambda *a, **kw: set())
    with Flask(__name__).test_request_context('/?id=1'):
        g.user_id = 1
        payload = inspect.unwrap(routes.get_positions)().get_json()
    row = payload['data']['positions'][0]
    assert row['symbol'] == 'AAPL' and row['symbol_name'] == 'Apple Inc.'
    assert row['size'] == 10 and row['unrealized_pnl'] == 10


def test_virtual_trades_use_strategy_market_and_one_catalog_query(catalog, monkeypatch):
    from app.routes.strategy_ledger_routes import _virtual_trades_payload
    from app.services import virtual_trading
    from app.services.live_trading import funding_reconciliation

    monkeypatch.setattr(virtual_trading, 'list_virtual_trades', lambda _: [
        {'id': 1, 'symbol': 'AAPL', 'type': 'open_long', 'price': 100, 'amount': 1, 'created_at': 1}])
    monkeypatch.setattr(funding_reconciliation, 'load_strategy_funding_summary', lambda *a, **kw: {'funding_payment': 0})
    with Flask(__name__).test_request_context('/'):
        payload = _virtual_trades_payload(1, leverage=1, market_type='spot', strategy={'market_category': 'USStock'})
    assert payload['items'][0]['symbol_name'] == 'Apple Inc.'
    assert payload['trades'] is payload['items']
    assert len([q for q in catalog if q.startswith('SELECT')]) == 1


@pytest.mark.parametrize('broker,row,name', [
    ('forthright', {'symbol': '00700.HK', 'market': 'HKStock'}, 'TENCENT'),
    ('forthright', {'symbol': 'AAPL', 'market': 'USStock'}, 'Apple Inc.'),
    ('alpaca', {'symbol': 'AAPL', 'asset_class': 'us_equity'}, 'Apple Inc.'),
    ('tiger', {'symbol': '700', 'market': 'HK', 'currency': 'HKD'}, 'TENCENT'),
    ('tiger', {'symbol': 'AAPL', 'currency': 'USD'}, 'Apple Inc.'),
    ('ibkr', {'symbol': '700', 'secType': 'STK', 'currency': 'HKD'}, 'TENCENT'),
    ('ibkr', {'symbol': 'AAPL', 'secType': 'STK', 'currency': 'USD'}, 'Apple Inc.'),
    ('webull', {'symbol': 'AAPL', 'instrument_type': 'EQUITY'}, 'Apple Inc.'),
])
def test_broker_positions_names_preserve_source(catalog, broker, row, name):
    row.update(quantity=100, avg_entry_price=10, unrealized_pnl=-1)
    original = deepcopy(row)
    with Flask(__name__).test_request_context('/', headers={'X-App-Lang': 'en-US'}):
        result = record_names.enrich_broker_position_names([row], broker)
    assert result == [{**original, 'symbol_name': name}]
    assert row == original


@pytest.mark.parametrize('broker,row', [
    ('forthright', {'symbol': 'AAPL', 'market': 'Futures'}),
    ('alpaca', {'symbol': 'AAPL', 'asset_class': 'crypto'}),
    ('ibkr', {'symbol': 'AAPL', 'secType': 'OPT', 'currency': 'USD'}),
    ('ibkr', {'symbol': 'AAPL', 'secType': 'STK', 'currency': 'CAD'}),
    ('webull', {'symbol': 'AAPL', 'instrument_type': 'OPTION'}),
    ('webull', {'symbol': 'AAPL'}),
    ('tiger', {'symbol': 'AAPL', 'market': 'SG', 'currency': 'USD'}),
    ('unknown', {'symbol': '00700.HK', 'market': 'HKStock'}),
])
def test_broker_names_do_not_guess_other_instruments(catalog, broker, row):
    with Flask(__name__).test_request_context('/'):
        assert record_names.enrich_broker_position_names([row], broker) == [row]
    assert catalog == []


@pytest.mark.parametrize('broker', ['forthright', 'tiger', 'webull', 'alpaca', 'ibkr'])
def test_broker_position_routes_attach_names(catalog, monkeypatch, broker):
    import inspect
    from types import SimpleNamespace
    from app.routes import openapi_brokers, alpaca, ibkr

    row = {'symbol': 'AAPL', 'market': 'USStock', 'asset_class': 'us_equity',
           'instrument_type': 'EQUITY', 'secType': 'STK', 'currency': 'USD', 'quantity': 2}
    client = SimpleNamespace(get_positions=lambda **kw: [row])
    if broker in {'alpaca', 'ibkr'}:
        module = {'alpaca': alpaca, 'ibkr': ibkr}[broker]
        monkeypatch.setattr(module, '_require_connected_client', lambda: (client, None))
        endpoint, args = module.get_positions, []
    else:
        monkeypatch.setattr(openapi_brokers, '_connected_client', lambda _: (client, None))
        endpoint, args = openapi_brokers.positions, [broker]
    with Flask(__name__).test_request_context('/'):
        payload = inspect.unwrap(endpoint)(*args).get_json()
    assert payload['success'] is True
    assert payload['data'][0]['symbol_name'] == 'Apple Inc.'
    assert 'symbol_name' not in row
