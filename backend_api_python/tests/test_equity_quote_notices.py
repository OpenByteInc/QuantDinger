import pandas as pd
import pytest

from app.services.strategy_runtime.quote_notices import EquityQuoteNotices
from app.services.strategy_runtime.price_freshness import filter_execution_prices


def test_transient_clock_lead_blocks_execution_but_only_persistent_skew_warns():
    notice = EquityQuoteNotices()
    now = pd.Timestamp("2026-12-21T16:00Z")
    key = "USStock:VLO"

    def observe(clock, lead, source="forthright"):
        timestamp = now + pd.Timedelta(seconds=clock)
        quotes = {key: dict(last=42, quote_time=timestamp.timestamp() + lead, source=source)}
        fresh = filter_execution_prices({key: 42}, quotes, now=timestamp, execution_mode="live")
        return notice.update(candidates=[dict(key=key)], positions={key: dict(amount=1)}, prices=fresh,
                             quotes=quotes, daily=True, market_closed=False, clock=clock, now=timestamp)

    assert observe(0, .4) == (False, None)
    assert observe(1, 0) == (True, None)
    assert observe(2, .2) == (False, None)
    ready, event = observe(3, .5)
    assert not ready and event[0] == "warning" and "ahead_by_0.500s" in event[1]
    notice = EquityQuoteNotices()
    assert observe(4, .2, "other")[1][0] == "warning"
    notice = EquityQuoteNotices()
    assert observe(5, 2) == (False, None)
    assert observe(6, 2) == (False, None)
    assert observe(7, 2)[1][0] == "warning"
    notice = EquityQuoteNotices()
    assert observe(7, 2.001)[1][0] == "warning"


def test_native_tick_deadline_is_independent_of_poll_rate_and_never_extends():
    notice = EquityQuoteNotices()
    key = "USStock:SCHB"
    start = pd.Timestamp("2026-12-24T15:15:10.4Z")

    def check(ms, offset):
        now = start + pd.Timedelta(milliseconds=ms)
        quote = dict(source="forthright", last=28, received_at_ms=round(now.timestamp() * 1000),
                     quote_time=start.floor("s").timestamp() + offset)
        prices = filter_execution_prices({key: 28}, {key: quote}, now=now, execution_mode="live")
        return notice.update(candidates=[], positions={key: {"amount": 1}}, prices=prices, quotes={key: quote},
                             market_closed=False, daily=True, clock=ms / 1000, now=now)

    for ms in range(0, 2600, 100):
        assert check(ms, 3) == (False, None)
    assert check(2600, 3) == (True, None)
    assert check(3000, 6) == (False, None)
    assert check(4500, 7) == (False, None)
    ready, warning = check(5700, 8)
    assert not ready and warning[0] == "warning"
    assert check(5800, 0)[0]


def test_rotation_of_early_ticks_does_not_inherit_another_symbols_deadline():
    from app.services.strategy_runtime.price_freshness import align_position_quotes

    notice, history = EquityQuoteNotices(), {}
    start = pd.Timestamp("2026-12-24T15:46:13.500Z")
    keys = ("USStock:VLO", "USStock:NRG")
    positions = {k: {"amount": 1} for k in keys}

    def check(seconds, stamps):
        now = start + pd.Timedelta(seconds=seconds)
        quotes = {key: dict(source="forthright", last=42, quote_time=start.floor("s").timestamp() + stamp,
                            received_at_ms=int(now.timestamp() * 1000)) for key, stamp in zip(keys, stamps)}
        prices = dict.fromkeys(keys, 42)
        align_position_quotes(prices, quotes, history, now.timestamp(), max_age=10)
        fresh = filter_execution_prices(prices, quotes, now=now, execution_mode="live")
        return notice.update(candidates=[], positions=positions, prices=fresh, quotes=quotes,
                             daily=True, market_closed=False, clock=seconds, now=now)

    assert check(0, (1, -9)) == (False, None)
    assert check(1, (1, 2)) == (False, None)
    assert check(2, (1, 2)) == (True, None)


def test_continuously_incomplete_portfolio_warns_even_when_waiting_symbols_rotate():
    notice = EquityQuoteNotices()
    keys = ("USStock:VLO", "USStock:NRG")
    for second in range(6):
        now = pd.Timestamp("2026-12-24T15:46:13.500Z") + pd.Timedelta(seconds=second)
        early, ready = keys[second % 2], keys[1 - second % 2]
        quote = dict(source="forthright", last=42, quote_time=now.timestamp() + .5)
        ok, event = notice.update(candidates=[], positions={k: {"amount": 1} for k in keys},
                                  prices={ready: 42}, quotes={early: quote}, daily=True,
                                  market_closed=False, clock=second, now=now)
        assert not ok
        if second < 5:
            assert event is None
        else:
            assert event[0] == "warning" and early in event[1]


def test_first_minute_of_monday_waits_for_new_quote_without_reusing_friday_close():
    key = "USStock:CPRT"
    stale = pd.Timestamp("2026-12-18T21:00Z")
    notice = EquityQuoteNotices()
    for second in (0, 1, 59, 60):
        now = pd.Timestamp("2026-12-21T14:30Z") + pd.Timedelta(seconds=second)
        quotes = {key: dict(last=42, quote_time=stale.timestamp(), source="forthright")}
        fresh = filter_execution_prices({key: 42}, quotes, now=now, execution_mode="live")
        ready, log = notice.update(candidates=[], positions={key: {"amount": 1}}, prices=fresh, quotes=quotes,
                                   daily=True, market_closed=False, clock=second, now=now)
        assert not fresh and not ready
        assert (log is None) if second < 60 else (log[0] == "warning" and "235860s" in log[1])


@pytest.mark.parametrize("market", ["HKStock", "USStock"])
def test_empty_daily_portfolio_ignores_probe_flapping(market):
    key = f"{market}:TEST"
    notice = EquityQuoteNotices()
    for clock in range(20):
        ready, event = notice.update(candidates=[{"key": key}], positions={},
            prices={key: 100} if clock % 2 else {}, quotes={}, daily=True,
            market_closed=False, clock=clock, now=pd.Timestamp("2026-11-30T07:00Z"))
        assert ready and event is None


def update(notice, clock, *, prices=None, closed=False, positions=None):
    return notice.update(candidates=[{"key": "HKStock:00001.HK"}],
        positions=positions if positions is not None else {"HKStock:00001.HK::long": {"amount": 100}},
        prices=prices or {}, quotes={"HKStock:00001.HK": {
            "quote_source": "tencent:quote", "quote_time": pd.Timestamp("2026-11-30T06:43Z").timestamp(),
        }}, daily=True, market_closed=closed, clock=clock, now=pd.Timestamp("2026-11-30T07:00Z"))


def test_partial_position_quotes_warn_immediately_and_include_diagnostics(monkeypatch):
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", "16")
    ready, event = update(EquityQuoteNotices(), 0, prices={"HKStock:00700.HK": 100})
    assert not ready and event[0] == "warning"
    assert "scope=positions, unavailable=1/1, max_age=960s" in event[1]
    assert "HKStock:00001.HK[source=tencent:quote,age=1020s]" in event[1]
    assert "portfolio_risk=waiting_for_quotes" in event[1]
    assert "daily_signals=per_symbol" in event[1]
    assert "new entries and runtime exits are paused" not in event[1]


def test_flapping_is_one_episode_with_bounded_reminders_and_stable_recovery():
    notice = EquityQuoteNotices()
    fresh = {"HKStock:00001.HK": 100}
    assert update(notice, 0)[1][0] == "warning"
    for clock in range(1, 300):
        ready, event = update(notice, clock, prices=fresh if clock % 2 else {})
        assert ready == bool(clock % 2)
        assert event is None
    assert update(notice, 300)[1][0] == "warning"
    assert update(notice, 310, prices=fresh) == (True, None)
    assert update(notice, 369, prices=fresh) == (True, None)
    assert update(notice, 370, prices=fresh) == (True, ("info", "Live price feed recovered"))
    assert update(notice, 371)[1][0] == "warning"


@pytest.mark.parametrize("closed", [False, True])
def test_close_or_flat_resets_notice_without_false_recovery(closed):
    notice = EquityQuoteNotices()
    update(notice, 0)
    assert update(notice, 1, closed=closed, positions=None if closed else {}) == (True, None)
    assert update(notice, 2)[1][0] == "warning"


def test_notice_recovery_delay_does_not_relax_execution_filter(monkeypatch):
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", "16")
    now = pd.Timestamp("2026-11-30T07:00Z")
    key = "HKStock:00001.HK"
    notice = EquityQuoteNotices()
    for clock, age in [(0, 961), (1, 950), (2, 970)]:
        accepted = filter_execution_prices({key: 100}, {key: {
            "last": 100, "quote_time": now.timestamp() - age,
        }}, now=now, execution_mode="live")
        ready, event = update(notice, clock, prices=accepted)
        assert ready == (age <= 960)
        assert bool(accepted) == (age <= 960)
        assert event is None if clock else event[0] == "warning"


def test_empty_intraday_portfolio_still_reports_missing_execution_quotes():
    ready, event = EquityQuoteNotices().update(candidates=[{"key": "USStock:AAPL"}], positions={},
        prices={}, quotes={}, daily=False, market_closed=False, clock=0,
        now=pd.Timestamp("2026-11-30T15:00Z"))
    assert not ready and event[0] == "warning"


def test_intraday_monitor_uses_same_probe_scope_as_price_loader():
    members = [{"key": f"USStock:S{index}"} for index in range(50)]
    assert EquityQuoteNotices().update(candidates=members, positions={}, prices={"USStock:S0": 100},
        quotes={}, daily=False, market_closed=False, clock=0,
        now=pd.Timestamp("2026-11-30T15:00Z")) == (True, None)
