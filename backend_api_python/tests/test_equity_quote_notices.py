import pandas as pd
import pytest

from app.services.strategy_runtime.quote_notices import EquityQuoteNotices
from app.services.strategy_runtime.price_freshness import filter_execution_prices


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
