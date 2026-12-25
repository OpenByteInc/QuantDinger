"""Exchange calendar boundaries and annual Shanghai updates."""

import os
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import market_schedule as schedule
from app.services import shanghai_calendar as sse
from app.services.backtest.metrics import _are_consecutive_equity_sessions


def utc(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("market", ["CNStock", "AStock"])
def test_shanghai_new_year_order_guard_and_bars(market):
    previous = utc("2026-12-31T02:00")
    closed = utc("2027-01-01T02:00")
    reopened = utc("2027-01-04T02:00")
    assert schedule.equity_order_session_error(market, now=previous) == ""
    assert schedule.equity_order_session_error(market, now=closed) == "equity_market_closed"
    assert not schedule.is_equity_bar_close(market, closed)
    assert schedule.equity_daily_execution_session(market, now=closed) is None
    assert schedule.equity_order_session_error(market, now=reopened) == ""
    assert schedule.equity_order_session_error(market, now=reopened, queued_at=previous) == "equity_order_session_expired"
    assert schedule.equity_order_session_error(market, now=utc("2027-01-04T04:00")) == "equity_market_closed"
    assert schedule.equity_daily_execution_session(market, now=reopened) == utc("2026-12-31")
    assert _are_consecutive_equity_sessions(pd.Timestamp(previous), pd.Timestamp(reopened), market)
    assert not _are_consecutive_equity_sessions(pd.Timestamp(previous), pd.Timestamp(closed), market)


@pytest.mark.parametrize("before,after", [
    ("2026-12-31", "2027-01-04"), ("2027-02-04", "2027-02-15"),
    ("2027-04-02", "2027-04-06"), ("2027-04-30", "2027-05-06"),
    ("2027-06-08", "2027-06-10"), ("2027-09-14", "2027-09-16"),
    ("2027-09-30", "2027-10-08"),
])
def test_sse_resumes_after_official_closures(before, after):
    assert schedule.next_rebalance_run(
        "CNStock", "daily", utc(before + "T08:00"), data_delay_minutes=60,
    ) == datetime.fromisoformat(after + "T08:00")
    assert schedule.latest_completed_session("CNStock", utc(after + "T07:14")) == utc(before)


def test_weekly_cutoff_skips_whole_closed_week_and_respects_year_boundary():
    assert schedule.equity_weekly_bar_cutoff("CNStock", utc("2027-02-16T02:00")).date() == date(2027, 2, 4)
    assert schedule.equity_weekly_bar_cutoff("CNStock", utc("2027-12-31T07:15")).date() == date(2027, 12, 31)
    assert schedule.next_rebalance_run("USStock", "weekly", utc("2025-12-29")) == datetime(2026, 1, 2, 21, 15)
    assert schedule.next_rebalance_run("CNStock", "monthly", utc("2026-12-31T08:00")) == datetime(2027, 1, 29, 7, 15)


@pytest.mark.parametrize("market,hour", [("HKStock", 8), ("USStock", 21), ("CNStock", 7)])
def test_long_running_worker_does_not_require_360_days_of_future_data(market, hour):
    now = utc("2027-01-01T12:00")
    assert schedule.next_rebalance_run(market, "daily", now) == datetime(2027, 1, 4, hour, 15)


@pytest.mark.parametrize("market,day,close", [
    ("HKStock", "2027-02-05", "04:00"),
    ("HKStock", "2027-12-24", "04:00"),
    ("HKStock", "2027-12-31", "04:00"),
    ("USStock", "2027-11-26", "18:00"),
])
def test_early_closes_remain_enforced_after_rollover(market, day, close):
    boundary = utc(day + "T" + close)
    assert schedule.is_equity_bar_close(market, boundary)
    assert schedule.equity_order_session_error(market, now=boundary) == "equity_market_closed"


@pytest.mark.parametrize("market,stamp", [("USStock", "2027-12-24T16:00"), ("HKStock", "2027-12-27T02:00")])
def test_observed_christmas_holidays(market, stamp):
    assert schedule.equity_order_session_error(market, now=utc(stamp)) == "equity_market_closed"


def test_us_and_hk_windows_roll_forward_in_same_process(monkeypatch):
    class Clock(datetime):
        year_now = 2026

        @classmethod
        def now(cls, tz=None):
            return datetime(cls.year_now, 12, 25, tzinfo=tz)

    monkeypatch.setattr(schedule, "datetime", Clock)
    for market in ("USStock", "HKStock"):
        Clock.year_now = 2026
        first = schedule._calendar(market)
        assert schedule._calendar(market) is first
        Clock.year_now += 1
        assert schedule._calendar(market).last_session.year == 2028
        assert first.last_session.year == 2027


def test_unknown_sessions_never_enable_orders_or_generate_fictitious_period_end(monkeypatch):
    import exchange_calendars

    truncated = exchange_calendars.get_calendar("XSHG", end="2026-12-29")
    monkeypatch.setattr(schedule, "_calendar", lambda market: truncated)
    assert schedule.equity_order_session_error("AStock", now=utc("2026-12-30T02:00")) == "equity_calendar_unavailable"
    assert schedule.equity_order_session_error("Crypto", now=utc("2026-12-30T02:00")) == ""
    for frequency in ("weekly", "monthly"):
        with pytest.raises(schedule.MarketScheduleError, match="nextMarketSessionUnavailable"):
            schedule.next_rebalance_run("CNStock", frequency, utc("2026-12-29"))
    with pytest.raises(schedule.MarketScheduleError, match="nextMarketSessionUnavailable"):
        schedule.next_rebalance_run("CNStock", "daily", utc("2026-12-30"))


def annual_page():
    def label(md):
        day = date(2027, *divmod(md, 100))
        return f"{day.month}月{day.day}日（星期{'一二三四五六日'[day.weekday()]}）"

    rows = []
    for name, first, last, resumes in (
        ("元旦", 101, 103, 104), ("春节", 205, 213, 215), ("清明节", 403, 405, 406),
        ("劳动节", 501, 505, 506), ("端午节", 609, 609, 610),
        ("中秋节", 915, 915, 916), ("国庆节", 1001, 1007, 1008),
    ):
        period = label(first) + ("至" + label(last) if last != first else "")
        rows.append(f"<tr><td>{name}：</td><td>{period}休市，{label(resumes)}起照常开市。</td></tr>")
    return "<strong>2027年休市安排</strong><table>" + "".join(rows) + "</table>"


def test_annual_page_agrees_with_bundled_calendar():
    year, dates = sse.parse_sse_holidays(annual_page())
    assert year == 2027
    assert tuple(d.isoformat() for d in dates) == sse._BUNDLED[year]


@pytest.mark.parametrize("bad", [
    "", "<strong>2027年休市安排</strong>", annual_page().replace("端午节", "元旦"),
    annual_page().replace("2027", "2028"),
    annual_page().replace("1月4日", "1月5日"), annual_page().split("<tr><td>国庆节")[0],
])
def test_malformed_or_partial_schedule_is_rejected(bad):
    with pytest.raises(ValueError):
        sse.parse_sse_holidays(bad)


@pytest.fixture
def awaiting_2027(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 26, tzinfo=tz)

    base = sse.XSHGExchangeCalendar.precomputed_holidays()
    monkeypatch.setattr(
        sse.XSHGExchangeCalendar, "precomputed_holidays", classmethod(lambda cls: base[base.year <= 2026]),
    )
    monkeypatch.setattr(sse, "datetime", Clock)
    monkeypatch.setattr(sse, "_extra", ())
    monkeypatch.setattr(sse, "_refresh_after", 0)
    monkeypatch.setattr(sse, "_BUNDLED", {})
    sse._build_calendar.cache_clear()
    yield
    sse._build_calendar.cache_clear()


def test_worker_adopts_new_year_without_restart_and_keeps_existing_data(monkeypatch, awaiting_2027):
    year, dates = sse.parse_sse_holidays(annual_page())
    read = Mock(side_effect=[OSError("offline"), [], [{"calendar_year": year, "holidays": dates}]])
    monkeypatch.setattr(sse, "_published_years", read)
    assert sse.shanghai_calendar().is_session("2026-12-31")
    assert sse.shanghai_calendar().last_session.year == 2026
    assert read.call_count == 1
    monkeypatch.setattr(sse, "_refresh_after", 0)
    assert sse.shanghai_calendar().last_session.year == 2026
    monkeypatch.setattr(sse, "_refresh_after", 0)
    extended = sse.shanghai_calendar()
    assert not extended.is_session("2027-02-05")
    assert extended.is_session("2027-02-15")
    assert sse.shanghai_calendar() is extended
    assert read.call_count == 3


def test_worker_never_skips_an_unpublished_year(monkeypatch, awaiting_2027):
    read = Mock(return_value=[{"calendar_year": 2028, "holidays": []}])
    monkeypatch.setattr(sse, "_published_years", read)
    assert sse.shanghai_calendar().last_session.year == 2026
    assert schedule.equity_order_session_error("CNStock", now=utc("2027-01-04T02:00")) == "equity_calendar_unavailable"


def test_refresh_does_not_store_stale_or_invalid_pages(monkeypatch, awaiting_2027):
    import requests
    from app.utils import db

    write = Mock(side_effect=AssertionError("unexpected database write"))
    monkeypatch.setattr(db, "get_db_transaction", write)
    monkeypatch.setattr(sse, "_published_years", lambda after: [])
    response = Mock(content=b"invalid")
    monkeypatch.setattr(requests, "get", Mock(return_value=response))
    with pytest.raises(ValueError):
        sse.refresh_sse_holidays()
    monkeypatch.setattr(sse, "parse_sse_holidays", lambda html: (2026, ()))
    assert sse.refresh_sse_holidays()["skipped"]
    write.assert_not_called()


@pytest.mark.integration
def test_maintenance_persists_idempotent_update_for_other_workers(monkeypatch, awaiting_2027):
    import requests
    from psycopg2.pool import ThreadedConnectionPool

    from app.celery_app import celery_app
    from app.tasks.maintenance import refresh_market_holidays
    from app.utils import db_postgres as pg

    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN is required")
    pool = ThreadedConnectionPool(1, 1, dsn, options="-c search_path=pg_temp")
    monkeypatch.setattr(pg, "_get_connection_pool", lambda: pool)
    monkeypatch.setattr(pg, "_acquire_conn_with_wait", lambda p: p.getconn())
    task = celery_app.conf.beat_schedule["market-holidays"]["task"]
    assert task == refresh_market_holidays.name
    assert celery_app.conf.task_routes[task]["queue"] == "maintenance"
    migration = Path(__file__).parents[1] / "migrations" / "20261225_market_holidays.sql"
    request = Mock(return_value=Mock(content=annual_page().encode()))
    monkeypatch.setattr(requests, "get", request)
    try:
        connection = pool.getconn()
        with connection, connection.cursor() as cursor:
            for _ in range(2):
                cursor.execute(migration.read_text(encoding="utf-8"))
        pool.putconn(connection)
        for _ in range(2):
            assert refresh_market_holidays.run() == {"year": 2027, "holidays": 18}
        assert len(sse._published_years(2026)) == 1
        monkeypatch.setattr(sse, "_refresh_after", 0)
        assert schedule.equity_order_session_error("CNStock", now=utc("2027-01-04T02:00")) == ""
        assert refresh_market_holidays.run() == {"skipped": True}
        assert request.call_count == 2
    finally:
        pool.closeall()
