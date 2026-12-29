"""Exercise the manager's empty portfolio path without an exchange connection."""
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import ai_investment_runtime as runtime


class Lane:
    invalidated = False

    def run(self, fn, *args):
        yield from ()
        return fn(*args)


def test_position_review_uses_one_risk_snapshot_across_slow_scan(monkeypatch):
    now = pd.Timestamp("2026-11-25 15:10:00Z")
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda tz: now))
    keys = ["USStock:" + name for name in ("AMZN", "META", "V", "BRK.B", "RTX", "ANET")]
    members = [dict(key=k, market="USStock") for k in keys]
    frames = dict.fromkeys(keys, pd.DataFrame({"close": [100.]}))
    box = runtime.InvestmentMailbox(7, 12, dict(frequency="adaptive", market="USStock", instruments=keys))
    box._check_headlines = Mock()
    box._quote_keys = Mock(return_value=None)
    box._exchange = Mock(return_value=[])
    prices = dict.fromkeys(keys[:-1], 100.)
    positions = [dict(symbol=k, size=2., side="long", entry_price=100.) for k in prices]
    tick = SimpleNamespace(active_prices=prices, price_clock=400, execution_session_open=True,
                           equity_stop_reason="", protected=set(), pending_count=0, positions_prices_fresh=True,
                           equity_positions=positions, current_equity=10000., risk_timestamp=now)
    quotes = {k: dict(last=v, quote_time=now.timestamp()) for k, v in prices.items()}
    latest = [tick]

    def scan(items):
        assert items == members[-1:]
        quotes[keys[0]] = dict(last=102., quote_time=now.timestamp())
        latest[0] = SimpleNamespace(**{**vars(tick), "active_prices": {**prices, keys[0]: 102.},
                                      "current_equity": 10004., "price_clock": 405})
        return {keys[-1]: 55.}, {keys[-1]: dict(last=55., quote_time=now.timestamp())}

    list(box.poll_tick(tick, Lane(), members, scan, quotes, "live", frames, 1, latest_tick=lambda: latest[0]))
    box._exchange.assert_called_once()
    state, = box._exchange.call_args.args
    assert state["prices"][keys[0]] == 102. and state["equity"] == 10004.
    assert state["weights"][keys[0]] == pytest.approx(20400 / 10004)
    row = dict(state="consumed", observation={"sizes": {}}, decision={"review_minutes": 1440}, age=300)
    assert runtime.review_event(row, state) == "positions_changed"
    box._exchange.reset_mock()
    box.next_poll = 0
    latest[0].positions_prices_fresh = False
    list(box.poll_tick(tick, Lane(), members, lambda _: ({}, {}), quotes, "live", frames, 1,
                       latest_tick=lambda: latest[0]))
    box._exchange.assert_not_called()


@pytest.mark.parametrize("start", ["2026-12-22T14:30Z", "2026-07-06T13:30Z"])
def test_only_us_manager_defers_new_reviews_until_thirty_minutes_after_open(start):
    box = runtime.InvestmentMailbox(1, 2, dict(frequency="adaptive", market="USStock"))
    box.poll = Mock(return_value=[])
    for seconds in [0, 1799, 1800]:
        tick = SimpleNamespace(active_prices={"USStock:A": 100}, price_clock=seconds, execution_session_open=True,
                               equity_stop_reason="", protected=set(), pending_count=0, positions_prices_fresh=True,
                               equity_positions=[], current_equity=5000,
                               risk_timestamp=pd.Timestamp(start) + pd.Timedelta(seconds=seconds))
        list(box.poll_tick(tick, Lane(), [], None, {}, "live"))
        assert box.poll.call_count == int(seconds >= 1800)


def test_rotation_cannot_spend_unconfirmed_reductions_or_reuse_a_stale_plan():
    a, b, c = "USStock:A", "USStock:B", "USStock:C"
    cfg = dict(frequency="adaptive", cap=100)
    initial = dict(sizes={a: 40}, weights={a: 80}, eligible=[a, b, c], prices={a: 100, b: 100, c: 100})
    plan = [dict(symbol=b, pct=15), dict(symbol=a, pct=0), dict(symbol=c, pct=65)]
    row = dict(observation=initial, cycle_id="rot", decision=dict(targets=plan))
    skipped = []
    assert runtime.orders(row, initial, cfg, skipped) == [dict(symbol=a, pct=0, ref="ai-rot-1")]
    assert skipped == [(b, "insufficient_cash"), (c, "insufficient_cash")]
    partial = dict(initial, sizes={a: 25}, weights={a: 50})
    assert not runtime.orders(row, partial, cfg)
    assert [t["symbol"] for t in runtime.orders(dict(row, observation=partial), partial, cfg)] == [a]
    flat = dict(initial, sizes={}, weights={})
    fresh = dict(observation=flat, cycle_id="new", decision=dict(targets=[plan[0], plan[2]]))
    assert [t["ref"] for t in runtime.orders(fresh, flat, cfg)] == ["ai-new-0", "ai-new-1"]


def test_single_name_drift_does_not_cancel_other_targets_or_spend_deferred_sales():
    a, b, c = "USStock:A", "USStock:B", "USStock:C"
    cfg = dict(frequency="adaptive", cap=100)
    initial = dict(sizes={a: 2}, weights={a: 60}, eligible=[a, b, c], prices={a: 100, b: 110, c: 50},
                   features={b: dict(close=85, vol=8)}, close_only=[])
    plan = [dict(symbol=a, pct=0), dict(symbol=b, pct=30), dict(symbol=c, pct=20)]
    row = dict(observation=initial, cycle_id="abcd", decision=dict(targets=plan))
    state = dict(initial, prices={a: 100, b: 112.5, c: 50}, close_only=[c])
    skipped = []
    result = runtime.orders(row, state, cfg, skipped)
    assert [r["ref"] for r in result] == ["ai-abcd-0", "ai-abcd-1"]
    assert skipped == [(c, "no_live_quote")]
    assert not runtime.orders(row, dict(initial, prices={a: 92, b: 110, c: 50}), cfg)
    drifted = dict(initial, prices={a: 100, b: 150, c: 50})
    assert [t["symbol"] for t in runtime.orders(row, drifted, cfg)] == [a, c]
    assert not runtime.orders(dict(row, decision=dict(targets=[plan[1], plan[1]])), state, cfg)


@pytest.mark.parametrize("state,status", [
    ("discarded", "discarded_before_order"), ("consumed", "adopted_plan_only"),
])
def test_previous_review_preserves_order_boundary_across_failed_retry(state, status):
    proposal = {"targets": [{"symbol": "USStock:ABC", "pct": 10}], "status": "filled", "notes": ["private"]}
    plan = runtime.previous_review({"decision": proposal, "state": state})
    assert plan == {"targets": proposal["targets"], "status": status}
    assert runtime.previous_review({"decision": {"failure": "invalid_plan"}, "state": "failed",
                                    "observation": {"previous": plan}}) == plan
    assert runtime.previous_review(None) == {}


@pytest.mark.parametrize("market", ["USStock", "HKStock"])
@pytest.mark.parametrize("case", ["initial", "retry", "due", "waiting", "held", "outage", "stale", "anchor"])
def test_opening_quotes(monkeypatch, market, case):
    now = pd.Timestamp("2026-11-25 15:00:00Z" if market == "USStock" else "2026-11-25 03:00:00Z")
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda tz: now))
    keys = [f"{market}:{i}" for i in range(97)]
    members = [dict(market=market, key=k) for k in keys]
    frames = dict.fromkeys(keys[1:], pd.DataFrame({"close": [30.]}))
    box = runtime.InvestmentMailbox(121, 1, dict(frequency="adaptive", market=market, instruments=keys))
    db = Mock()
    db.cursor().fetchone.return_value = {
        "retry": dict(state="failed", age=901),
        "due": dict(state="consumed", age=905, review_minutes=15),
        "waiting": dict(state="thinking", age=21),
    }.get(case)
    monkeypatch.setattr(runtime, "get_pg_transaction", lambda: nullcontext(db))
    box._exchange = Mock(return_value=[])
    tick = SimpleNamespace(active_prices={}, price_clock=1, execution_session_open=True,
                           equity_stop_reason="", protected=set(), pending_count=0, positions_prices_fresh=True,
                           equity_positions=[], current_equity=5000, risk_timestamp=now)
    quotes = {}
    if case == "held":
        tick.positions_prices_fresh = False
        tick.equity_positions = [dict(symbol=keys[1], size=2)]
    if case == "anchor":
        tick.active_prices[keys[1]] = 32.
        quotes[keys[1]] = dict(quote_time=now.timestamp(), last=32.)

    def scan(items):
        if case == "waiting":
            assert [m["key"] for m in items] == keys[1:2]
            return {}, {}
        assert [m["key"] for m in items] == keys[2 if case == "anchor" else 1:]
        marks = {} if case == "outage" else {k: 31. for k in keys[2:]}
        return marks, {k: dict(last=v, quote_time=now.timestamp(), stale=case == "stale") for k, v in marks.items()}

    batch = Mock(side_effect=scan)
    assert list(box.poll_tick(tick, Lane(), members, batch, quotes, "live", frames, 1)) == []
    assert batch.call_count == int(case != "held")
    if case in ("outage", "held", "stale", "waiting"):
        box._exchange.assert_not_called()
        return
    state, = box._exchange.call_args.args
    assert len(state["eligible"]) == 96
    assert state["close_only"] == ([] if case == "anchor" else [keys[1]])
    assert state["prices"][keys[2]] == 31.


def test_expired_decision_is_discarded_once_without_submitting(monkeypatch):
    box = runtime.InvestmentMailbox(121, 1, dict(frequency="adaptive", market="USStock"))
    db = Mock()
    cur = db.cursor()
    cur.fetchone.side_effect = [None, dict(
        state="ready", age=301, decision={"targets": [{"symbol": "USStock:ABC", "pct": 10}]},
        cycle_id="old", observation={}, requested_at=datetime.now(timezone.utc))]
    monkeypatch.setattr(runtime, "get_pg_transaction", lambda: nullcontext(db))
    monkeypatch.setattr(runtime, "append_strategy_log", Mock())
    assert box._exchange({"close_only": []}) == []
    assert "state='discarded'" in cur.execute.call_args_list[-2].args[0]
    assert '"state": "discarded"' in cur.execute.call_args.args[1][-1]
