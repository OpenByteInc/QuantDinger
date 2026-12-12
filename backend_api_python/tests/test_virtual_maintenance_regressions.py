from types import SimpleNamespace
import sys
from datetime import datetime, timedelta, timezone

import pytest
from tests.test_virtual_account_maintenance import (
    _dt, _FundingConnection, _LiquidationConnection,
)
from app.services import virtual_trading as v


@pytest.mark.parametrize('uptime', [0.0, 1.0, 299.0, 300.0, 10000.0])
def test_review_funding_uses_size_at_settlement(monkeypatch, uptime):
    monkeypatch.setattr(v.time, 'monotonic', lambda: uptime)
    moment = _dt('2026-12-04 10:00')
    settlement = _dt('2026-12-04 08:00')
    state = {
        'moment': moment, 'queries': [], 'funding_since': None,
        'carried': 0, 'dedupe_row': None,
        'positions': [{'id': 1, 'user_id': 7, 'symbol': 'BTC/USDT',
                       'symbol_canonical': 'BTC/USDT', 'side': 'long',
                       'size': 10, 'entry_price': 100, 'current_price': 100,
                       'strategy_run_id': 1}],
        'trades': [
            {'created_at': _dt('2026-12-04 07:00'), 'type': 'open_long', 'amount': 1},
            {'created_at': _dt('2026-12-04 09:00'), 'type': 'add_long', 'amount': 9},
        ],
    }
    from datetime import timezone
    timestamp = int(settlement.replace(tzinfo=timezone.utc).timestamp() * 1000)
    monkeypatch.setattr(v, 'get_db_connection', lambda: _FundingConnection(state))
    monkeypatch.setattr(v, '_funding_sync_last', {})
    monkeypatch.setattr(v, '_funding_history', lambda *a, **kw: ('binance', [(timestamp, .001, 100)]))
    monkeypatch.setattr(v, '_close_map', lambda *a: {timestamp: 100})
    assert v.accrue_virtual_funding(42, now=moment) == pytest.approx(-.1)
    queries_after_first = len(state['queries'])
    assert v.accrue_virtual_funding(42, now=moment) == 0
    assert len(state['queries']) == queries_after_first


def test_review_liquidation_keeps_each_symbol(monkeypatch):
    state = {'queries': [], 'positions': [
        {'id': i, 'symbol': symbol, 'symbol_canonical': symbol, 'side': 'long',
         'size': 1000, 'entry_price': 100, 'current_price': 100,
         'market_type': 'swap', 'strategy_run_id': 1}
        for i, symbol in enumerate(['BTC/USDT', 'ETH/USDT'], 1)
    ]}
    monkeypatch.setattr(v, 'get_db_connection', lambda: _LiquidationConnection(state))
    monkeypatch.setitem(sys.modules, 'app.utils.strategy_runtime_logs',
                        SimpleNamespace(append_strategy_log=lambda *a, **k: None))
    assert v.liquidate_virtual_positions(9, {'BTC/USDT': 99, 'ETH/USDT': 99}) == 2
    rows = [p for q, p in state['queries']
            if 'INSERT INTO qd_strategy_virtual_trades' in q and "'bad_debt'" not in q]
    assert [(p[5], p[6]) for p in rows] == [
        ('BTC/USDT', 'BTC/USDT'), ('ETH/USDT', 'ETH/USDT')]


@pytest.mark.parametrize('uptime', [0.0, 1.0, 29.0, 10000.0])
def test_review_sweep_eventually_reaches_account_51(monkeypatch, uptime):
    class Cursor:
        def execute(self, sql, params=()):
            self.is_ids = 'SELECT DISTINCT candidates.strategy_id' in sql
        def fetchall(self):
            return ([{'strategy_id': i} for i in range(1, 52)] if self.is_ids
                    else [{'symbol': 'BTC/USDT'}])
        def close(self): pass
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def cursor(self): return Cursor()
    seen = []
    monkeypatch.setattr(v, 'get_db_connection', Connection)
    monkeypatch.setattr(v, '_virtual_strategy', lambda *a, **kw: {'execution_mode': 'signal'})
    monkeypatch.setattr(v, '_public_marks', lambda *a: {})
    monkeypatch.setattr(v, 'accrue_virtual_funding', lambda sid: seen.append(sid))
    monkeypatch.setattr(v, 'liquidate_virtual_positions', lambda *a: 0)
    monkeypatch.setenv('VIRTUAL_ACCOUNT_SYNC_MAX_STRATEGIES', '50')
    monkeypatch.setattr(v, '_virtual_account_sync_cursor', 0)
    monkeypatch.setattr(v, '_virtual_account_sync_last', None)
    clock = [uptime]
    monkeypatch.setattr(v.time, 'monotonic', lambda: clock[0])
    for _ in range(2):
        v.sync_virtual_accounts()
        touched = len(seen)
        v.sync_virtual_accounts()
        assert len(seen) == touched
        clock[0] += 30
    assert 51 in seen


@pytest.mark.parametrize('marks', [{}, {'BTC/USDT': float('nan')}, {'BTC/USDT': float('inf')},
                                 {'BTC/USDT': -1}, {'BTC/USDT': 99}])
def test_incomplete_or_invalid_marks_cannot_liquidate_a_portfolio(monkeypatch, marks):
    state = {'queries': [], 'positions': [
        {'id': i, 'symbol': symbol, 'symbol_canonical': symbol, 'side': 'long',
         'size': 1000, 'entry_price': 100, 'current_price': 1,
         'market_type': 'swap', 'strategy_run_id': 1}
        for i, symbol in enumerate(['BTC/USDT', 'ETH/USDT'], 1)
    ]}
    monkeypatch.setattr(v, 'get_db_connection', lambda: _LiquidationConnection(state))
    assert v.liquidate_virtual_positions(9, marks) == 0
    assert not any('INSERT INTO' in q or 'DELETE FROM' in q for q, _ in state['queries'])


@pytest.mark.parametrize('age', [None, 3600, -60])
def test_public_marks_reject_missing_old_and_future_quote_times(monkeypatch, age):
    from app.data_sources import DataSourceFactory
    quote = {'last': 100}
    if age is not None:
        quote['timestamp'] = (v.time.time() - age) * 1000
    monkeypatch.setattr(DataSourceFactory, 'get_tickers', lambda *a, **kw: {'BTC/USDT': quote})
    assert v._public_marks({'market_category': 'Crypto', 'market_type': 'swap'}, ['BTC/USDT']) == {}


def test_virtual_marks_skip_broken_and_stale_quotes_without_discarding_valid_symbols(monkeypatch):
    from app.data_sources import DataSourceFactory

    stamp = str(int(v.time.time() * 1000))
    ticks = {
        "BTC/USDT": {"last": "bad", "timestamp": stamp},
        "ETH/USDT": {"last": 100, "stale": True, "timestamp": stamp},
        "SOL/USDT": {"last": 95, "timestamp": stamp},
    }
    monkeypatch.setattr(DataSourceFactory, "get_tickers", lambda *a, **kw: ticks)
    assert v._public_marks({"market_category": "Crypto", "market_type": "swap"}, list(ticks)) == {"SOL/USDT": 95}


def test_public_marks_use_stock_market_and_configured_crypto_venue(monkeypatch):
    from app.data_sources import DataSourceFactory
    calls = []
    def quotes(market, symbols, **kw):
        calls.append((market, symbols, kw))
        return {symbol: {'last': 100, 'timestamp': v.time.time() * 1000} for symbol in symbols}
    monkeypatch.setattr(DataSourceFactory, 'get_tickers', quotes)
    assert v._public_marks({'market_category': 'USStock', 'market_type': 'spot'}, ['INTC']) == {'INTC': 100}
    assert calls[-1][0] == 'USStock'
    assert v._public_marks({'market_category': 'Crypto', 'market_type': 'swap',
                            'exchange_config': {'exchange_id': 'okx'}}, ['BTC/USDT']) == {'BTC/USDT': 100}
    assert calls[-1][2] == {'exchange_id': 'okx', 'market_type': 'swap'}


def test_replay_handles_hourly_settlement_partial_reduction_and_reopening():
    anchor = datetime(2026, 12, 4, 9)
    trades = [
        {'created_at': anchor - timedelta(minutes=40), 'type': 'open_long', 'amount': 3},
        {'created_at': anchor - timedelta(minutes=20), 'type': 'reduce_long', 'amount': 2},
        {'created_at': anchor, 'type': 'add_long', 'amount': 9},
        {'created_at': anchor + timedelta(minutes=20), 'type': 'close_long', 'amount': 10},
        {'created_at': anchor + timedelta(minutes=40), 'type': 'open_long', 'amount': 2},
    ]
    assert v._funding_size_at(trades, 0, anchor) == 1
    assert v._funding_size_at(trades, 0, anchor + timedelta(hours=1)) == 2


def test_replay_rejects_untraceable_or_invalid_positions():
    now = datetime(2026, 12, 4, 9)
    for amount in [1, float('nan'), float('inf')]:
        with pytest.raises(ValueError):
            v._funding_size_at([{'created_at': now - timedelta(hours=1), 'type': 'close_long', 'amount': amount}], 0, now)


def test_binance_history_preserves_settlement_mark_and_bounds(monkeypatch):
    monkeypatch.setattr(v, '_http_json', lambda *a: [
        {'fundingTime': 10000, 'fundingRate': '.001', 'markPrice': '123.45'}])
    assert v._binance_funding_history('BTCUSDT', 0, 20000) == [(10000, .001, 123.45)]


def test_virtual_sweep_schedules_even_when_live_position_sync_is_disabled(monkeypatch):
    from app.services.pending_orders import account_maintenance as module
    seen = []
    monkeypatch.setattr(module, 'schedule_virtual_account_sync', lambda worker: seen.append(worker))
    worker = SimpleNamespace(_position_sync_enabled=False)
    module.maybe_sync_positions(worker)
    assert seen == [worker]


@pytest.mark.parametrize('uptime', [0.0, 1.0, 29.0, 10000.0])
def test_background_sweep_only_runs_in_trading_and_never_overlaps(monkeypatch, uptime):
    from app.services.pending_orders import account_maintenance as module
    starts = []
    monkeypatch.setattr(module.time, 'monotonic', lambda: uptime)
    class Thread:
        def __init__(self, **kwargs): pass
        def is_alive(self): return True
        def start(self): starts.append(1)
    monkeypatch.setattr(module.threading, 'Thread', Thread)
    worker = SimpleNamespace()
    monkeypatch.setenv('QD_PROCESS_ROLE', 'api')
    module.schedule_virtual_account_sync(worker)
    assert not starts
    monkeypatch.setenv('QD_PROCESS_ROLE', 'trading')
    module.schedule_virtual_account_sync(worker)
    worker._last_virtual_sync_ts = 0
    module.schedule_virtual_account_sync(worker)
    assert starts == [1]


@pytest.mark.parametrize('already_liquidatable', [False, True])
def test_tick_checks_margin_before_matching_and_again_after_fills(monkeypatch, already_liquidatable):
    events = []
    monkeypatch.setattr(v, 'mark_virtual_positions', lambda *a: events.append('mark'))
    def liquidate(*args):
        events.append('liquidate')
        return int(already_liquidatable)
    monkeypatch.setattr(v, 'liquidate_virtual_positions', liquidate)
    def match(*args, **kwargs):
        events.append('fill')
        assert kwargs['strategy_run_id'] == 2
        return [{'id': 1}]
    monkeypatch.setattr(v, 'match_virtual_limit_orders', match)
    assert v.reconcile_virtual_tick(42, {'BTC/USDT': 99}, strategy_run_id=2)
    assert events == (['mark', 'liquidate'] if already_liquidatable else
                      ['mark', 'liquidate', 'fill', 'mark', 'liquidate'])


def test_invalid_or_conflicting_match_prices_never_reach_the_ledger(monkeypatch):
    monkeypatch.setattr(v, 'get_db_connection', lambda: pytest.fail('No usable price'))
    for marks in ({'BTC/USDT': float('inf')}, {'BTC/USDT': 'invalid'},
                  {'BTC/USDT': 100, 'Crypto:BTC/USDT': 90}):
        assert v.match_virtual_limit_orders(42, marks) == []
