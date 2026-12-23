import inspect
from types import SimpleNamespace

import pandas as pd
import pytest
from flask import Flask, g

from app.services.backtest_replay import replay_page
from app.services.strategy_v2.snapshot import MarketDataSnapshotStore


SYMBOL = "Crypto:BTC/USDT@okx:swap"


def saved_run(snapshot=None):
    return {"timeframe": "1h", "start_date": "2024-12-07", "end_date": "2026-12-07",
            "result": {"dataProvenance": {"kind": "market", "requestedStart": "2024-12-07T00:00:00Z",
                       "requestedEnd": "2026-12-07T23:00:00Z",
                       "symbols": [{"instrument": SYMBOL, **(snapshot or {})}]}}}


def test_two_year_snapshot_pages_cover_every_original_candle_without_overlap(tmp_path):
    index = pd.date_range("2024-12-06", "2026-12-08", freq="h")
    frame = pd.DataFrame({name: range(1, len(index) + 1)
                          for name in ("open", "high", "low", "close", "volume")}, index=index)
    store = MarketDataSnapshotStore(tmp_path)
    run = saved_run(store.save(frame))
    cursor = None
    timestamps = []
    sizes = []
    while True:
        page = replay_page(run, SYMBOL, before_time=cursor, snapshot_store=store)
        assert page["source"] == "snapshot"
        assert page["timeframe"] == "1h"
        current = [row["time"] for row in page["candles"]]
        assert current == sorted(current)
        if cursor is not None:
            assert max(current) < cursor
        timestamps.extend(current)
        sizes.append(len(current))
        if not page["has_more"]:
            break
        cursor = page["next_before"]
    expected = frame.loc["2024-12-07":"2026-12-07"]
    assert len(sizes) > 10
    assert sizes[0] == 1500
    assert len(timestamps) == len(set(timestamps)) == len(expected)
    assert sorted(timestamps) == [int(t.tz_localize("UTC").timestamp()) for t in expected.index]


def test_missing_snapshot_uses_same_instrument_and_exclusive_cursor(tmp_path):
    end = int(pd.Timestamp("2026-12-07T23:00:00Z").timestamp())
    rows = [dict(time=end - i * 3600, open=1, high=2, low=1, close=2, volume=3) for i in range(2000)]
    calls = []

    def fetch(**kwargs):
        calls.append(kwargs)
        # Include the boundary like some upstream providers do.
        return [r for r in rows if r["time"] <= kwargs["before_time"]][:kwargs["limit"]]

    page = replay_page(saved_run({"snapshotId": "a" * 64}), SYMBOL,
                       snapshot_store=MarketDataSnapshotStore(tmp_path),
                       kline_service=SimpleNamespace(get_kline=fetch))
    assert page["source"] == "historical_market_data"
    assert len(page["candles"]) == 1500
    assert page["has_more"]
    assert len({row["time"] for row in page["candles"]}) == 1500
    assert all(c["exchange_id"] == "okx" and c["market_type"] == "swap" for c in calls)
    assert all(c["timeframe"] == "1h" and c["limit"] <= 1000 for c in calls)


@pytest.mark.parametrize("cursor", ["nan", "inf", "-1", "oops"])
def test_invalid_cursor_rejected_before_reading_market_data(cursor):
    with pytest.raises(ValueError):
        replay_page(saved_run(), SYMBOL, before_time=cursor)


def test_symbol_outside_run_is_rejected():
    with pytest.raises(ValueError):
        replay_page(saved_run(), "USStock:AAPL")


def test_historical_pages_stop_at_run_start():
    run = saved_run()
    beginning = int(pd.Timestamp("2024-12-07T00:00:00Z").timestamp())
    rows = [dict(time=beginning + i * 3600, open=1, high=2, low=1, close=2, volume=1) for i in range(-5, 5)]
    page = replay_page(run, SYMBOL, before_time=beginning + 3 * 3600,
                       kline_service=SimpleNamespace(get_kline=lambda **_: rows))
    assert [row["time"] for row in page["candles"]] == [beginning + i * 3600 for i in range(3)]
    assert not page["has_more"]


def test_snapshot_integrity_failure_does_not_silently_substitute_prices():
    def corrupt(_):
        raise ValueError("strategyV2.snapshotHashMismatch")
    with pytest.raises(ValueError, match="snapshotHashMismatch"):
        replay_page(saved_run({"snapshotId": "a" * 64}), SYMBOL,
                    snapshot_store=SimpleNamespace(load=corrupt))


def test_replay_route_resolves_authenticated_owner_before_snapshot_read(monkeypatch):
    from app.routes import backtest_center as routes
    calls = []

    def get_run(**kwargs):
        calls.append(kwargs)
        return None

    monkeypatch.setattr(routes, "get_strategy_backtest_repository",
                        lambda: SimpleNamespace(get_run=get_run))
    with Flask(__name__).test_request_context("/?run_id=7&user_id=999&symbol=anything"):
        g.user_id = 42
        response, status = inspect.unwrap(routes.get_strategy_backtest_replay)()
        assert status == 404
        assert response.json["data"] is None
    assert calls == [{"user_id": 42, "run_id": 7}]
