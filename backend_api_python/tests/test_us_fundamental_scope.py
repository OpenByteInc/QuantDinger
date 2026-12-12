from types import SimpleNamespace

import pytest

from app.services import fundamental_sync
from app.services.fundamental_data import _yfinance_history_symbol
from app.services.market import data_scope, symbol_search


def test_foreign_quotes_do_not_enter_us_search_or_name_cache(monkeypatch):
    quotes = [
        ('000040.KS', 'KSC'), ('ABC.L', 'LSE'), ('0029.KL', 'KLS'), ('AAPL.TW', 'NMS'),
        ('UNKNOWN', ''), ('AAPL', 'NMS'), ('BRK-B', 'NYQ'), ('BABA', 'NYQ'),
    ]
    rows = [dict(symbol=s, exchange=e, quoteType='EQUITY', shortname='Company') for s, e in quotes]
    response = SimpleNamespace(status_code=200, json=lambda: dict(quotes=rows))
    monkeypatch.setattr('requests.get', lambda *a, **kw: response)
    seen = []
    monkeypatch.setattr(symbol_search, 'persist_seed_name', lambda _, s, name: seen.append(s))
    result = symbol_search._search_us_yahoo('a', 30)
    assert [item['symbol'] for item in result] == seen == ['AAPL', 'BRK-B', 'BABA']


def test_old_us_external_cache_cannot_supply_unverified_search_results(monkeypatch):
    old = {'symbol_search:USStock:ABC:10': [dict(symbol='ABC.L', market='USStock', name='Foreign')]}
    monkeypatch.setattr(symbol_search, '_market_cache', SimpleNamespace(get=old.get))
    monkeypatch.setattr(symbol_search, '_search_us_yahoo', lambda *a: [])
    assert symbol_search._search_external_symbols('USStock', 'ABC', 10, set()) == []
    assert symbol_search.find_market_symbol('USStock', '000040.KS') is None


def test_legacy_off_market_rows_are_excluded_before_history_requests(monkeypatch):
    foreign = ['000040.KS', '0071M0.KQ', '0029.KL', '00406A.TW', 'SHOP.TO', 'BHP.AX', 'VUAG.LN']
    rows = [dict(market='USStock', symbol=s) for s in foreign + ['AAPL', 'BRK.B', 'BRK.B', 'BF-B']]
    monkeypatch.setattr(fundamental_sync, 'query', lambda *a: rows)
    assert [m['symbol'] for m in data_scope.market_members('USStock')] == ['AAPL', 'BRK.B', 'BF-B']
    for symbol in foreign:
        with pytest.raises(ValueError, match='marketMismatch'):
            _yfinance_history_symbol('USStock', symbol)
    assert _yfinance_history_symbol('USStock', 'BRK.B') == 'BRK-B'
    assert _yfinance_history_symbol('HKStock', '00700.HK') == '0700.HK'


def test_legacy_share_classes_require_listing_evidence_only_for_market_jobs(monkeypatch):
    lookups = []

    def lookup(market, *, symbol):
        lookups.append((market, symbol))
        return [{'symbol': symbol}] if symbol in {'BRK.B', 'MKC.V'} else []

    monkeypatch.setattr(data_scope, 'market_members', lookup)
    for symbol in ('AAPL', 'BRK.B', 'MKC.V'):
        assert data_scope.eligible_sync_item('USStock', symbol, 'USStock')
    assert not data_scope.eligible_sync_item('USStock', 'GTC.V', 'USStock')
    assert data_scope.eligible_sync_item('USStock', 'BRK.B', None)
    assert lookups == [('USStock', symbol) for symbol in ('BRK.B', 'MKC.V', 'GTC.V')]


def test_field_diagnostics_only_include_partial_reports_across_all_pages(monkeypatch):
    rows = [dict(state=state, missing=missing, ready=False) for state, missing in [
        ('partial', ['revenue']), ('partial', ['revenue', 'net_income']),
        ('no_data', ['revenue', 'net_income']), ('stale', ['net_income']),
    ]]
    monkeypatch.setattr(fundamental_sync, 'scope_members', lambda *a, **kw: [])
    monkeypatch.setattr('app.services.fundamental_coverage.member_coverage', lambda *a, **kw: rows)
    monkeypatch.setattr(fundamental_sync, 'query', lambda *a: None)
    coverage = fundamental_sync.market_status(1, 'USStock', page_size=1)['coverage']
    assert coverage['partial_missing_fields'] == {'revenue': 2, 'net_income': 1}
    assert len(coverage['items']) == 1
    assert coverage['ready'] == 0


def test_progress_read_does_not_rescan_the_whole_market(monkeypatch):
    monkeypatch.setattr(fundamental_sync, 'scope_members', lambda *a: pytest.fail('unexpected scope load'))
    answers = iter([dict(id=18), [dict(status='failed', count=24), dict(status='cancelled', count=7807)], []])
    monkeypatch.setattr(fundamental_sync, 'query', lambda *a: next(answers))
    progress = fundamental_sync.market_progress('USStock')
    assert progress['total'] == 7831
    assert progress['counts']['failed'] == 24
    with pytest.raises(ValueError):
        fundamental_sync.market_progress('Crypto')
