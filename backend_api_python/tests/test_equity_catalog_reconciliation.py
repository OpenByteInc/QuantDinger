from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.services import symbol_master_sync as sync
from app.services.strategy_v2.deployment import StrategyV2DeploymentService


@pytest.mark.parametrize("market,exchange", [("HKStock", "HKEX"), ("USStock", "NASDAQ")])
def test_official_snapshot_retires_only_its_scope_and_reactivates_incoming(monkeypatch, market, exchange):
    calls = []
    cursor = SimpleNamespace(
        execute=lambda sql, params=(): calls.append((sql, params)),
        fetchone=lambda: {"total": 2}, close=lambda: None,
    )
    @contextmanager
    def connection():
        yield SimpleNamespace(cursor=lambda: cursor, commit=lambda: calls.append(("COMMIT", ())))
    monkeypatch.setattr(sync, "get_db_connection", connection)
    rows = sync.EquitySymbolSnapshot([
        sync.SymbolMasterRow(market, symbol, symbol, exchange) for symbol in ("A", "B")
    ], market, (exchange,))
    assert sync.upsert_symbol_master(rows) == 2
    update = next((sql, params) for sql, params in calls if sql.startswith("UPDATE"))
    assert update[1] == (market, exchange)
    assert "market_type = 'spot' AND instrument_id = ''" in update[0]
    inserts = [sql for sql, _ in calls if "INSERT INTO qd_market_symbols" in sql]
    assert len(inserts) == 2 and all("is_active = 1" in sql for sql in inserts)
    assert calls[-1][0] == "COMMIT"
    assert not any("DELETE" in sql for sql, _ in calls)


@pytest.mark.parametrize("market,exchange", [("HKStock", "HKEX"), ("USStock", "NASDAQ")])
def test_partial_or_fallback_rows_never_retire_existing_catalog(market, exchange):
    cursor = SimpleNamespace(execute=lambda *args: pytest.fail("Partial list retired records"))
    sync._retire_equity_snapshot(cursor, [sync.SymbolMasterRow(market, "A", "A", exchange)])


def test_suspiciously_small_snapshot_fails_before_any_write():
    calls = []
    cursor = SimpleNamespace(execute=lambda sql, params: calls.append(sql), fetchone=lambda: {"total": 100})
    rows = sync.EquitySymbolSnapshot([sync.SymbolMasterRow("HKStock", "00700", "T", "HKEX")], "HKStock", ("HKEX",))
    with pytest.raises(ValueError, match="shrank"):
        sync._retire_equity_snapshot(cursor, rows)
    assert all(sql.startswith("SELECT") for sql in calls)


def test_empty_snapshot_fails_without_database_access(monkeypatch):
    monkeypatch.setattr(sync, "get_db_connection", lambda: pytest.fail("Empty snapshot touched DB"))
    with pytest.raises(ValueError, match="Empty"):
        sync.upsert_symbol_master(sync.EquitySymbolSnapshot([], "USStock", ("NASDAQ",)))


@pytest.mark.parametrize("body", [
    "<html>upstream error</html>",
    "Symbol|Security Name|Test Issue|ETF\nAAPL|Apple|N|N",
    "Symbol|Security Name|Test Issue|ETF\nAAPL|Apple\nFile Creation Time: 11302026",
    "Symbol|Security Name|Test Issue|ETF\n|Apple|N|N\nFile Creation Time: 11302026",
    "Symbol|Security Name|Test Issue|ETF\nAAPL|Apple|N|N|extra\nFile Creation Time: 11302026",
    "Symbol|Security Name|Test Issue|ETF\nFile Creation Time: 11302026",
])
def test_invalid_us_directory_is_not_a_complete_snapshot(monkeypatch, body):
    monkeypatch.setattr(sync.requests, "get", lambda *a, **kw: SimpleNamespace(text=body, raise_for_status=lambda: None))
    with pytest.raises(ValueError):
        sync._fetch_nasdaq_trader_file("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt")


def test_us_snapshot_requires_both_directories_and_has_no_hk_lot_requirement(monkeypatch):
    nasdaq = [{"Symbol": "AAPL", "Security Name": "Apple", "Test Issue": "N", "ETF": "N"}]
    other = [{"ACT Symbol": "IBM", "Security Name": "IBM", "Test Issue": "N", "ETF": "N", "Exchange": "N"}]
    monkeypatch.setattr(sync, "_fetch_nasdaq_trader_file", lambda url: nasdaq if "nasdaqlisted" in url else other)
    rows = sync.fetch_us_stock_symbols()
    assert isinstance(rows, sync.EquitySymbolSnapshot)
    assert rows.market == "USStock" and "NYSE" in rows.exchanges
    assert all(row.board_lot is None for row in rows)
    other.clear()
    with pytest.raises(ValueError, match="Both"):
        sync.fetch_us_stock_symbols()


@pytest.mark.parametrize("market,symbols,error", [
    ("HKStock", ["02947.HK"], "brokerAccounts.forthright.lotUnavailable"),
    ("HKStock", ["02915.HK", "02947.HK"], "brokerAccounts.forthright.lotUnavailable"),
    ("HKStock", ["00700.HK", "02947.HK"], "brokerAccounts.forthright.unsupportedMarket"),
    ("USStock", ["AAPL", "IBM"], "brokerAccounts.forthright.lotUnavailable"),
])
def test_deployment_keeps_single_all_missing_and_non_lot_errors_blocked(market, symbols, error):
    def validate(symbol, market):
        raise ValueError(error)
    client = SimpleNamespace(validate_instrument=validate)
    with pytest.raises(ValueError, match=error):
        StrategyV2DeploymentService._validate_broker_instruments(
            client, [{"market": market, "symbol": symbol} for symbol in symbols],
        )


def test_us_symbols_without_board_lots_pass_actual_broker_validation():
    from app.services.openapi_brokers.forthright import ForthrightClient
    client = object.__new__(ForthrightClient)
    client.is_futures = False
    client.strategy_units = True
    assert StrategyV2DeploymentService._validate_broker_instruments(
        client, [{"market": "USStock", "symbol": s} for s in ("AAPL", "IBM")],
    ) == []


def test_valid_us_directory_footer_is_removed(monkeypatch):
    body = "Symbol|Security Name|Test Issue|ETF\nAAPL|Apple|N|N\nFile Creation Time: 11302026||||\n"
    monkeypatch.setattr(sync.requests, "get", lambda *a, **kw: SimpleNamespace(text=body, raise_for_status=lambda: None))
    rows = sync._fetch_nasdaq_trader_file("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt")
    assert rows == [{"Symbol": "AAPL", "Security Name": "Apple", "Test Issue": "N", "ETF": "N"}]


def test_failed_directory_sync_preserves_catalog(monkeypatch):
    def fail():
        raise ConnectionError("Incomplete directory download")
    monkeypatch.setitem(sync.FETCHERS, "USStock", fail)
    monkeypatch.setattr(sync, "get_db_connection", lambda: pytest.fail("Failed download touched DB"))
    result = sync.sync_symbol_master(["USStock"])
    assert result["USStock"]["ok"] is False


def test_invalid_scope_never_touches_database():
    cursor = SimpleNamespace(execute=lambda *args: pytest.fail("Invalid scope touched DB"))
    rows = sync.EquitySymbolSnapshot([sync.SymbolMasterRow("USStock", "AAPL", "Apple", "NASDAQ")], "HKStock", ("HKEX",))
    with pytest.raises(ValueError, match="scope"):
        sync._retire_equity_snapshot(cursor, rows)


def test_hk_official_fetch_carries_reconciliation_scope(monkeypatch):
    from app.services.market import hk_board_lots
    monkeypatch.setattr(hk_board_lots, "_download", lambda: {
        "as_of": "2026-11-30", "records": [{"symbol": "00700", "name": "Tencent", "currency": "HKD",
            "asset_class": "equity", "board_lot": 100}],
    })
    rows = sync.fetch_hk_stock_symbols_hkex()
    assert isinstance(rows, sync.EquitySymbolSnapshot)
    assert rows.market == "HKStock" and rows.exchanges == ("HKEX",)
    assert rows[0].board_lot == 100 and rows[0].rules_as_of == "2026-11-30"


def test_hk_operator_catalog_hides_inactive_records(monkeypatch):
    from app.services.market import instrument_catalog
    calls = []
    cursor = SimpleNamespace(
        execute=lambda sql, params: calls.append(sql), fetchone=lambda: {"total": 0},
        fetchall=lambda: [], close=lambda: None,
    )
    @contextmanager
    def connection():
        yield SimpleNamespace(cursor=lambda: cursor)
    monkeypatch.setattr(instrument_catalog, "get_db_connection", connection)
    assert instrument_catalog.list_instrument_catalog("HKStock")["total"] == 0
    assert all("is_active = 1" in sql for sql in calls)


@pytest.mark.parametrize("code,exchange", [
    ("A", "NYSE American"), ("N", "NYSE"), ("P", "NYSE Arca"),
    ("Z", "Cboe BZX"), ("V", "IEX"), ("F", "Texas Stock Exchange"), ("M", "NYSE Texas"),
])
def test_us_directory_maps_current_listing_exchanges(monkeypatch, code, exchange):
    nasdaq = [{"Symbol": "AAPL", "Security Name": "Apple", "Test Issue": "N", "ETF": "N"}]
    other = [{"ACT Symbol": "EXAMPLE", "Security Name": "Example ETF", "Test Issue": "N", "ETF": "Y",
              "Exchange": code}]
    monkeypatch.setattr(sync, "_fetch_nasdaq_trader_file", lambda url: nasdaq if "nasdaqlisted" in url else other)
    rows = sync.fetch_us_stock_symbols()
    assert isinstance(rows, sync.EquitySymbolSnapshot)
    assert [(row.symbol, row.exchange, row.asset_class) for row in rows] == [
        ("AAPL", "NASDAQ", "equity"), ("EXAMPLE", exchange, "etf"),
    ]
    assert exchange in rows.exchanges
    assert {"F", "M"}.issubset(rows.exchanges)


def test_test_issue_on_unknown_exchange_cannot_block_us_catalog(monkeypatch):
    nasdaq = [{"Symbol": "AAPL", "Security Name": "Apple", "Test Issue": "N", "ETF": "N"}]
    other = [
        {"ACT Symbol": "IBM", "Security Name": "IBM", "Test Issue": "N", "ETF": "N", "Exchange": "N"},
        {"ACT Symbol": "MTEST", "Security Name": "Test", "Test Issue": "Y", "ETF": "N", "Exchange": "?"},
    ]
    monkeypatch.setattr(sync, "_fetch_nasdaq_trader_file", lambda url: nasdaq if "nasdaqlisted" in url else other)
    assert [row.symbol for row in sync.fetch_us_stock_symbols()] == ["AAPL", "IBM"]


def test_unknown_real_exchange_fails_with_context_without_retiring_catalog(monkeypatch):
    nasdaq = [{"Symbol": "AAPL", "Security Name": "Apple", "Test Issue": "N", "ETF": "N"}]
    other = [{"ACT Symbol": "NEW", "Security Name": "New", "Test Issue": "N", "ETF": "N", "Exchange": "?"}]
    monkeypatch.setattr(sync, "_fetch_nasdaq_trader_file", lambda url: nasdaq if "nasdaqlisted" in url else other)
    monkeypatch.setattr(sync, "get_db_connection", lambda: pytest.fail("Incomplete catalog touched DB"))
    result = sync.sync_symbol_master(["USStock"])["USStock"]
    assert result["ok"] is False
    assert "code='?'" in result["error"] and "symbol='NEW'" in result["error"]
