from datetime import datetime, timezone

from unittest.mock import Mock

import pytest

from app.services import strategy_share as share
from app.services.ai_allocation import _daily_averages, parse_plan, validate_targets
from app.services.ai_investment import FACTORS, source, validate
from app.services.ai_investment_runtime import observation, orders


def form(**changes):
    return dict(dict(name="Model 1", model="configured", market="USStock", symbols=["AAPL", "NVDA"],
                     capital=100000, mode="signal", frequency="h1", weights=dict.fromkeys(FACTORS, 20),
                     cap=35, stop=5, drawdown=10, take=0, profit=20), **changes)


@pytest.mark.parametrize("change", [
    {"symbols": ["AAPL", "AAPL"]}, {"symbols": ["NVDA\npass"]}, {"symbols": []},
    {"symbols": ["NVDA@swap"]}, {"market": "Crypto", "symbols": ["BTC/USDT@okx:swap"]},
    {"market": "HKStock", "symbols": ["700", "00700.HK"]}, {"stop": 0}, {"drawdown": float("nan")},
    {"take": float("inf")}, {"cap": 101}, {"capital": -100}, {"frequency": "tick"},
    {"weights": dict.fromkeys(FACTORS, 0)}, {"mode": "live", "credentialId": 7},
    {"mode": "live", "confirmed": True}, {"mode": "live", "confirmed": "false", "credentialId": 7},
])
def test_reject_unbounded_deployments(change):
    with pytest.raises(ValueError):
        validate(form(**change))


@pytest.mark.parametrize("market,symbol", [
    ("USStock", "AAPL"), ("HKStock", "00700.HK"), ("CNStock", "600519"), ("Crypto", "BTC/USDT")])
def test_model_and_user_text_never_in_script(market, symbol):
    cfg = validate(form(market=market, symbols=[symbol], preference="arbitrary instructions"))
    code = source(cfg)
    assert symbol in code and "arbitrary" not in code and "configured" not in code
    assert "order_target_percent" in code


def test_accept_one_json_object_and_reject_ambiguous_or_truncated_responses():
    raw = '{"decision_id":"fresh","targets":[{"symbol":"USStock:AAPL","pct":5}]}'
    for wrapped in ["```json\n" + raw + "\n```", "```\n" + raw + "\n```", "Result:\n" + raw]:
        assert parse_plan(wrapped, "fresh") == parse_plan(raw, "fresh")
    for invalid in [raw[:-1], raw + raw, "Example: " + raw.replace("fresh", "old"), "```json\n" + raw,
                    raw.replace('"pct":5', '"pct":0,"pct":5'), raw + " notes", "{}"]:
        with pytest.raises(ValueError):
            parse_plan(invalid, "fresh")


def scenario():
    cfg = validate(form())
    a, b = cfg["instruments"]
    state = observation(cfg, {a: 100, b: 300}, [{"symbol": a, "side": "long", "size": 150, "entry_price": 105}], 100000)
    data = {a: {"daily_close_volume": [1]}, b: {"daily_close_volume": [1], "news": ["event"]}}
    response = {"targets": [
        {"symbol": a, "pct": "hold", "scores": {"technical": 70}, "reason": "stable"},
        {"symbol": b, "pct": 10, "scores": {"technical": 80, "events": 40}, "reason": "momentum"},
    ]}
    return cfg, state, data, response


@pytest.mark.parametrize("reason", ["150日均线", "below MA150", "200-day moving average", "EMA(50)"])
def test_unavailable_moving_averages_cannot_justify_an_order(reason):
    cfg, state, data, response = scenario()
    rows = [[n, n, 100] for n in range(1, 31)]
    assert _daily_averages(rows) == {"5": 28, "10": 25.5, "20": 20.5, "30": 15.5}
    assert _daily_averages(rows[:3]) == {}
    data[cfg["instruments"][1]]["daily_close_volume"] = rows
    response["targets"][1]["reason"] = reason
    with pytest.raises(ValueError, match="unsupported_average_period"):
        validate_targets(cfg, state, data, response)
    response["targets"][1]["reason"] = "above MA20"
    assert validate_targets(cfg, state, data, response)["targets"]


def test_weights_tilt_and_execution_freshness():
    cfg, state, data, response = scenario()
    decision = validate_targets(cfg, state, data, response)
    assert "[60.0] technical=80 events=40" in decision["notes"][1]
    a, b = cfg["instruments"]
    assert decision["targets"] == [{"symbol": b, "pct": 10}]
    cycle = dict(observation=state, decision=decision, cycle_id="test")
    assert orders(cycle, state, cfg) == [dict(symbol=b, pct=10, ref="ai-test-0")]
    assert not orders(cycle, dict(state, sizes={}), cfg)
    assert not orders(cycle, dict(state, prices={a: 100, b: 312}), cfg)
    assert not observation(cfg, {a: 100}, [], 100000)
    cfg["weights"]["events"] = 100
    blocked = validate_targets(cfg, state, data, response)
    assert not blocked["targets"]
    assert "hold (blocked 10%) [46.7]" in blocked["notes"][1]
    data[b] = {}
    missing = validate_targets(cfg, state, data, response)
    assert not missing["targets"]
    assert "[—]" in missing["notes"][1]


def test_never_turn_reduction_into_purchase_after_price_drift():
    cfg, state, _, _ = scenario()
    a, _ = cfg["instruments"]
    cycle = dict(observation=state, decision={"targets": [dict(symbol=a, pct=14.9)]}, cycle_id="small")
    assert orders(cycle, state, cfg)[0]["pct"] == 14.9
    repriced = dict(state, prices={**state["prices"], a: 99}, weights={a: 14.85})
    assert not orders(cycle, repriced, cfg)


@pytest.mark.parametrize("bad", [-1, 36, 102, True, None, "buy", float("nan")])
def test_bad_plan_rejected_whole(bad):
    cfg, state, data, response = scenario()
    response["targets"][1]["pct"] = bad
    with pytest.raises(ValueError):
        validate_targets(cfg, state, data, response)


def test_hold_exit_unknown_and_excess():
    cfg, state, data, response = scenario()
    cfg["cap"] = 100
    response["targets"][1]["pct"] = 90
    with pytest.raises(ValueError):
        validate_targets(cfg, state, data, response)
    for row in response["targets"]:
        row["pct"] = 0
    assert validate_targets(cfg, state, data, response)["action"] == "exit"
    response["targets"][1]["symbol"] = "USStock:OTHER"
    with pytest.raises((KeyError, ValueError)):
        validate_targets(cfg, state, data, response)


@pytest.mark.parametrize("prefs", [
    {}, {"fields": []}, {"fields": ["pnl"]}, {"fields": ["credentials"]},
    {"fields": ["stats"], "delay": -1}, {"fields": ["stats"], "days": True},
    {"fields": ["stats"], "delay": 1440, "days": 1},
])
def test_invalid_public_fields(prefs):
    with pytest.raises(ValueError):
        share.preferences(prefs)


@pytest.mark.parametrize("mode", ["signal", "live"])
def test_public_projection_never_forwards_owner_fields(monkeypatch, mode):
    now = datetime.now(timezone.utc)

    class Cursor:
        def execute(self, query, args):
            self.query = query

        def fetchone(self):
            return dict(stamp=now, currency="USD", market_category="USStock", strategy_name="user title",
                        ai=dict(model="test", frequency="h1", drawdown=12, preference="private"))

        def fetchall(self):
            if "FROM qd_market_assets" in self.query:
                return [dict(symbol="AAPL", name="Apple Inc.", name_zh="", name_en="Apple Inc.")]
            assert ("virtual" in self.query) == (mode == "signal")
            return [dict(symbol="AAPL", side="long", current_price=100, size=10, price=99, type="open_long",
                         created_at=now, order_id=123, user_id=42)]

    metrics = dict(initial_capital=10000, equity=12500, status="running", execution_mode=mode)
    monkeypatch.setattr(share, "_load_current_equity", lambda *a, **kw: {1: metrics})
    data = share.snapshot(Cursor(), dict(strategy_id=1, owner_id=42), ["returnPct", "positions", "trades", "settings"])
    assert set(data) == {"asOf", "running", "returnPct", "positions", "trades", "settings", "symbolNames"}
    assert data["symbolNames"]["AAPL"]["en"] == "Apple Inc."
    assert data["returnPct"] == 25
    assert data["positions"] == [dict(symbol="AAPL", side="long", weight=8)]
    assert set(data["trades"][0]) == {"symbol", "price", "action", "at"}
    assert data["settings"] == {"frequency": "h1", "drawdown": 12}
    title = share.snapshot(Cursor(), dict(strategy_id=1, owner_id=42), ["name"])
    assert title["name"] == "user title"
    assert set(title) == {"asOf", "running", "name"}


@pytest.mark.parametrize("missing", ["pnl", "trades", "capital"])
def test_trade_details_require_explicit_financial_visibility(missing):
    fields = ["pnl", "capital", "trades", "tradeDetails"]
    assert "tradeDetails" in share.preferences({"fields": fields})["fields"]
    with pytest.raises(ValueError):
        share.preferences({"fields": [f for f in fields if f != missing]})


@pytest.mark.parametrize("action,profit", [("open_long", None), ("reduce_long", -1.5), ("close_short", -1.5)])
def test_trade_projection_distinguishes_realized_pnl_and_fees(action, profit):
    row = dict(symbol="ETH/USDT", type=action, price=12.1, amount=0.125, commission_quote=0.00075,
               profit=-1.5, value=1.5125, created_at=datetime.now(timezone.utc), credential_id=3)
    legacy = share._trade(row, False)
    assert set(legacy) == {"symbol", "action", "price", "at"}
    assert share._trade(row, True) == dict(legacy, quantity=0.125, notional=1.5125, fee=0.00075, grossPnl=profit)
    assert share._trade(dict(row, profit=0, type="close_long"), True)["grossPnl"] == 0


def test_public_decisions_are_bounded_deduplicated_and_do_not_include_notes_or_opaque_targets():
    key = "Crypto:ETH/USDT@okx:spot"
    row = dict(requested_at=datetime.now(timezone.utc),
               observation=dict(trigger="price_move:" + key, eligible=[key], prices={key: 1}, weights={key: 8.2}),
               decision=dict(action="rebalance", factor="events", notes=["private"], outlook="private",
                             targets=[dict(symbol=key, pct=4), dict(symbol="private", pct=4)]))
    cur = Mock()
    cur.fetchone.side_effect = [{"entries": [{"at": str(i)} for i in range(20)]}, row]
    entries = share._decision_history(cur, 118)
    assert len(entries) == 20
    assert entries[0] == {"at": share.utc(row["requested_at"]), "action": "rebalance", "trigger": "price_move",
                          "factor": "events", "count": 1,
                          "changes": [{"symbol": "ETH/USDT", "before": 8.2, "target": 4}]}
    for latest in [None, row]:
        cur.fetchone.side_effect = [{"entries": entries}, latest]
        assert share._decision_history(cur, 118) == entries
    cur.fetchone.side_effect = [None, None]
    assert share._decision_history(cur, 118) == []


def test_public_read_strips_legacy_mode_and_restricts_referral(monkeypatch):
    from contextlib import nullcontext

    db = Mock()
    cur = db.cursor.return_value
    monkeypatch.setattr(share, "get_pg_connection", lambda: nullcontext(db))
    ref = "rs_" + "f" * 32
    cur.fetchone.side_effect = [
        dict(payload={"mode": "paper", "running": True}, referral_code=ref),
        {"owner_id": 42}, None, None,
    ]
    assert share.read_public("A" * 43) == {"running": True, "referralCode": ref}
    assert share.resolve_referrer_id(ref) == 42
    assert share.resolve_referrer_id("32") == 32
    for invalid in (ref, "rs_", "rs_" + "g" * 32):
        with pytest.raises(ValueError):
            share.resolve_referrer_id(invalid)
    assert share.read_public("A" * 43) is None


def test_owner_reopens_legacy_link_without_replacing_original(monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "isolated-test-key")
    cur = Mock()
    row = dict(strategy_id=2, owner_id=1, token_hash=share._token_hash("B" * 43), encrypted_token=None)
    alias = share._owner_token(cur, row)
    encrypted, digest, sid, uid, original = cur.execute.call_args.args[1]
    assert (sid, uid, original) == (2, 1, row["token_hash"])
    assert alias not in encrypted and digest == share._token_hash(alias)
    row.update(encrypted_token=encrypted, alias_hash=digest)
    assert share._owner_token(cur, row) == alias
    assert share._owner_token(cur, dict(row, alias_hash=None)) is None
    assert share._owner_token(cur, dict(row, encrypted_token="invalid")) is None
    assert cur.execute.call_count == 1


@pytest.mark.parametrize("url", ["//other.test/track", "data:image/svg+xml,abc", "javascript:alert(1)",
                                 "/avatar2.jpg?token=secret", "https://avatars.githubusercontent.com@evil.org/u/3",
                                 "https://avatars.githubusercontent.com/u/2?token=secret"])
def test_avatar_is_restricted_and_contact_details_are_never_display_names(url):
    assert share._public_author(dict(nickname="Kai", username="abc", avatar=url)) == {"name": "Kai"}
    assert share._public_author(dict(nickname="user@example.org", username="+1 555 123-4567", avatar=url)) is None
    assert share._public_author(dict(username="Trader", avatar="/avatar2.jpg")) == {
        "name": "Trader", "avatar": "/avatar2.jpg"}


def test_snapshot_author_and_manager_risk_are_separately_scoped(monkeypatch):
    metrics = dict(initial_capital=5000, equity=5000, status="running", execution_mode="signal")
    monkeypatch.setattr(share, "_load_current_equity", lambda *a, **kw: {7: metrics})
    cur = Mock()
    row = {"strategy_id": 7, "owner_id": 43}
    info = dict(stamp=datetime.now(timezone.utc), strategy_name="Title",
                ai=dict(frequency="adaptive", drawdown=0, manager_drawdown=9.5, preference="private"))
    cur.fetchone.return_value = info
    old = share.snapshot(cur, row, ["name", "settings"])
    assert "author" not in old and cur.execute.call_count == 1
    assert old["settings"] == {"frequency": "adaptive", "managed": True, "drawdown": 9.5}
    avatar = "https://avatars.githubusercontent.com/u/123?v=4"
    cur.fetchone.side_effect = [info, dict(nickname="Ada", username="private", avatar=avatar, email="private")]
    fields = share.preferences({"fields": ["author", "returnPct"]})["fields"]
    data = share.snapshot(cur, row, fields)
    assert cur.execute.call_args.args[1] == (43,)
    assert data["author"] == {"name": "Ada", "avatar": avatar}
    assert "private" not in str(data) and "settings" not in data and "name" not in data


def test_preview_names_the_owner_but_keeps_old_links_anonymous(monkeypatch):
    from contextlib import nullcontext

    db = Mock()
    cur = db.cursor.return_value
    monkeypatch.setattr(share, "get_pg_transaction", lambda: nullcontext(db))
    cur.fetchone.side_effect = [
        {"id": 3}, {"strategy_id": 3, "owner_id": 9, "token_hash": "a" * 64, "encrypted_token": None,
                    "preferences": {"fields": ["curve"]}, "expires_at": None},
        {"nickname": "Ada", "username": "private", "avatar": "/avatar2.jpg"},
    ]
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "isolated-test-key")
    settings = share.manage(9, 3, "GET", None)
    assert share._TOKEN_PATTERN.fullmatch(settings["token"])
    assert settings["byline"] == {"name": "Ada", "avatar": "/avatar2.jpg"}
    assert settings["fields"] == ["curve"]
    assert cur.execute.call_args.args[1] == (9,)
