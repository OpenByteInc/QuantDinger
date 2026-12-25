import json
import os
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.services import strategy_share as service
from app.services.run_share_details import _review, disclosed_names, position
from app.services.run_share_proof import _canonical, seal, verify_export, verify_history


@pytest.mark.parametrize("mode", ["signal", "live"])
@pytest.mark.parametrize("count", [0, 50, 51, 1237])
def test_complete_trade_projection(monkeypatch, mode, count):
    now = datetime.now(timezone.utc)
    metrics = dict(initial_capital=100, equity=105, status="running", execution_mode=mode)
    monkeypatch.setattr(service, "_load_current_equity", lambda *a, **kw: {3: metrics})
    cur = Mock()
    cur.fetchone.return_value = dict(stamp=now, market_category="Crypto")
    cur.fetchall.return_value = [
        dict(symbol="BTC/USDT", type="buy", price=i, created_at=now, credential_id=45,
             amount=10, commission_quote=1, value=i * 10) for i in range(count, 0, -1)
    ]
    frame = service.snapshot(cur, dict(strategy_id=3, owner_id=7), ["trades"])
    sql, args = cur.execute.call_args.args
    assert args == (3, 7) and "LIMIT" not in sql.upper() and "created_at DESC, id DESC" in sql
    assert ("virtual" in sql) == (mode == "signal")
    assert "earlierTrades" not in frame and len(frame["trades"]) == count
    if count:
        assert frame["trades"][0]["price"] == count
        assert frame["trades"][-1] == dict(symbol="BTC/USDT", action="buy", price=1, at=service.utc(now))


def test_curve_includes_first_sample_and_pre_reset_drawdown():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    now = start + timedelta(days=100)
    cur = Mock()
    cur.fetchall.return_value = [
        dict(id=i+1, initial_capital=1000, equity=1250 if i == 0 else 1000,
             captured_at=start + timedelta(minutes=5 * i)) for i in range(9000)
    ] + [dict(id=9001, initial_capital=100, equity=101, captured_at=now - timedelta(minutes=1))]
    points, drawdown = service._curve(cur, 1, 2, 100, 102, now)
    assert "LIMIT" not in cur.execute.call_args.args[0].upper()
    assert len(points) == 752
    assert points[0] == [service.utc(start), 25]
    assert points[-1] == [service.utc(now), 2]
    assert drawdown == 20


def test_history_roundtrip_binds_every_row_and_reuses_unchanged_blocks():
    cur = Mock()
    cur.fetchall.return_value = []
    frame = dict(referralCode="r", trades=[dict(price=i) for i in range(1026, 0, -1)],
                 curve=[[i, i / 10] for i in range(1120)])
    original = deepcopy(frame)
    service.pack_history(cur, 1, frame)
    parts = {key: json.loads(payload) for sid, key, payload in cur.executemany.call_args.args[1]}
    assert len(parts) == 6 and not frame["trades"] and len(frame["curve"]) == 1
    with pytest.raises(ValueError):
        service.unpack_history(deepcopy(frame), [], None)
    cached = deepcopy(frame)
    service.unpack_history(cached, [], frame["historyId"])
    assert cached["reuseHistory"] and "_blocks" not in cached
    service.unpack_history(frame, [parts[k] for k in frame["_blocks"]], None)
    original["historyId"] = frame["historyId"]
    seal(original)
    assert original == frame and frame["proof"]["offset"] == 0
    original["trades"][-1]["price"] = 9
    cur.fetchall.side_effect = lambda: [dict(digest=k) for k in cur.execute.call_args.args[1][1] if k in parts]
    service.pack_history(cur, 1, original)
    assert len(cur.executemany.call_args.args[1]) == 1
    assert original["proof"]["head"] != frame["proof"]["head"]
    assert original["historyId"] != frame["historyId"]


@pytest.mark.parametrize("missing", service.REVIEW_GRANT)
def test_analysis_requires_explicit_grants(missing):
    visible = service.REVIEW_GRANT - {missing}
    if missing == "decisionDetails":
        assert service.preferences(dict(fields=list(visible)))
    else:
        with pytest.raises(ValueError):
            service.preferences(dict(fields=list(visible)))


def test_public_review_projects_only_display_fields():
    entry = dict(state="ready", action="rebalance", at="2026-12-23T11:45:00Z", trigger="initial",
                 outlook="Market momentum.", targets=[["HKStock:01044.HK", 22.3]], minutes=90,
                 rationale=[["HKStock:01044.HK", "Retest support"], ["USStock:TEST", "secret: private"]],
                 watch={"USStock:W": 3}, levels={"USStock:W": {"above": 42}},
                 assessment={"lesson": "Wait for confirmation", "internal": "private"},
                 execution=[dict(symbol="01044.HK", status="filled", filled=500, price=22.4, order_id="private")],
                 notes="private", prompt="private", model="private", ref="private", credits="private")
    view = _review(entry, None)
    assert "private" not in json.dumps(view)
    assert view["changes"] == [{"symbol": "01044.HK", "target": 22.3}]
    assert view["analysis"]["outlook"] == "Market momentum."
    assert view["analysis"]["orders"][0]["filled"] == 500
    assert view["analysis"]["levels"] == [["W", "above", 42]]
    bad = _review(dict(entry, state="failed", issue="provider"), None)
    assert bad["action"] == "failed" and bad["issue"] == "review_provider" and "analysis" not in bad


def test_position_and_execution_reconcile_without_counting_open_pnl_twice():
    holding = dict(symbol="01044.HK", size=500, entry_price=22.4, current_price=21.98, side="long",
                   credential_id=77, unrealized_pnl=999)
    assert position(holding, 49751.58, "HKStock", False) == dict(symbol="01044.HK", side="long", weight=22.09)
    detail = position(holding, 49751.58, "HKStock", True)
    assert detail["marketValue"] == 10990 and detail["quantity"] == 500 and detail["changePct"] == -1.875
    assert detail["unrealizedPnl"] == -210
    assert position(dict(holding, side="short"), 1000, "HKStock", True)["unrealizedPnl"] == 210
    assert position(dict(holding, current_price=None), 1000, "HKStock", True)["unrealizedPnl"] is None
    row = dict(symbol="01044.HK", type="open_long", price=22.4, amount=500, profit=None, value=11200,
               commission_quote=38.42, fee_status="actual", created_at=datetime.now(timezone.utc))
    fill = service._trade(row, True)
    assert fill["grossPnl"] is None and round(fill["netImpact"] + detail["unrealizedPnl"], 2) == -248.42
    assert service._trade(dict(row, type="reduce_long", profit=100), True)["netImpact"] == 61.58
    assert service._trade(dict(row, type="reduce_long"), True)["netImpact"] is None
    assert service._trade(dict(row, fee_status="pending", commission_quote=0), True)["netImpact"] is None


def test_window_carries_public_prefix_and_snapshot_binds_timestamp():
    first = dict(asOf="2026-01-01", referralCode="ref", trades=[{"price": i} for i in range(50, 0, -1)])
    seal(first)
    next_frame = dict(asOf="2026-01-02", referralCode="ref", earlierTrades=True,
                      trades=[{"price": i} for i in range(52, 2, -1)])
    seal(next_frame, first)
    full = dict(asOf="2026-01-02", referralCode="ref", trades=[{"price": i} for i in range(52, 0, -1)])
    seal(full)
    assert next_frame["proof"]["offset"] == 2
    assert next_frame["proof"]["head"] == full["proof"]["head"]
    assert verify_history(next_frame, full) == 50
    assert verify_history(first, full) == 50
    changed = deepcopy(first)
    changed["asOf"] = "2026-01-03"
    seal(changed)
    assert changed["proof"]["head"] == first["proof"]["head"]
    assert changed["proof"]["digest"] != first["proof"]["digest"]
    changed["trades"].reverse()
    seal(changed)
    assert changed["proof"]["head"] != first["proof"]["head"]
    hidden = dict(asOf="2026-01-01", referralCode="ref")
    seal(hidden)
    assert set(hidden["proof"]) == {"version", "digest"}
    verify_export(hidden)


def test_offline_verifier_detects_an_edit_even_after_rehashing():
    saved = dict(asOf="2026-01-01", referralCode="ref", trades=[dict(price=i) for i in range(90)])
    seal(saved)
    later = deepcopy(saved)
    later["trades"][-1]["price"] = 200
    with pytest.raises(ValueError, match="digest"):
        verify_export(later)
    seal(later)
    with pytest.raises(ValueError, match="differs"):
        verify_history(saved, later)
    later["trades"] = saved["trades"][:-1]
    seal(later)
    with pytest.raises(ValueError, match="differs"):
        verify_history(saved, later)


def test_catalog_lookup_scopes_names_to_visible_instruments_and_leaves_trade_chain_stable():
    cur = Mock()
    cur.fetchall.return_value = [
        dict(symbol="01044", name="HENGAN", name_zh="恒安国际", name_en="HENGAN"),
        dict(symbol="00175", name="GEELY", name_zh="吉利汽车", name_en="GEELY"),
    ]
    frame = dict(referralCode="ref", trades=[dict(symbol="01044.HK")], positions=[dict(symbol="1044")],
                 decisions=[dict(changes=[dict(symbol="03690.HK")], analysis=dict(
                     reasons=[["00175.HK", "Test"]], levels=[["00700.HK", "above", 430]],
                     orders=[dict(symbol="00005.HK")], watch=[["00006.HK", 4]]))])
    assert disclosed_names(cur, "HKStock", {}) == {}
    assert disclosed_names(cur, "Crypto", frame) == {}
    cur.execute.assert_not_called()
    names = disclosed_names(cur, "HKStock", frame)
    assert cur.execute.call_args.args[1] == ("HKStock", ["00005", "00006", "00175", "00700", "01044", "03690"])
    assert names["01044.HK"] == names["1044"]
    assert names["1044"]["en"] == "HENGAN"
    assert names["00175.HK"]["zh-CN"] == "吉利汽车"
    assert names["00175.HK"]["zh-TW"] == "吉利汽車"
    assert "03690.HK" not in names
    seal(frame)
    before = frame["proof"]
    frame["symbolNames"] = names
    seal(frame)
    assert frame["proof"]["digest"] != before["digest"]
    assert frame["proof"]["head"] == before["head"]


def test_shared_browser_vector():
    data = dict(asOf="2026-12-24T10:00:00Z", referralCode="rs_test", name="Test ✓",
                trades=[dict(price=22.40, quantity=500, grossPnl=None, fee=38.42),
                        dict(price=0.00000012, quantity=0.000004, fee=0)],
                curve=[[0.0, -0.0, 1e-6, 1e-7, 1e20, 1e21]])
    seal(data)
    assert _canonical(data["curve"]) == "[[0,0,0.000001,1e-7,100000000000000000000,1e+21]]"
    digest = data["proof"].pop("digest")
    assert digest == sha256(_canonical(data).encode()).hexdigest()


def test_delayed_snapshot_reads_only_published_blocks_postgres(monkeypatch):
    dsn = os.getenv("TEST_AI_USAGE_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    import psycopg2
    from psycopg2.extras import RealDictCursor

    db = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    monkeypatch.setattr(service, "get_pg_connection", lambda: nullcontext(db))
    token = "x" * 43
    try:
        cur = db.cursor()
        cur.execute("""
            SET LOCAL search_path TO pg_temp;
            CREATE TEMP TABLE qd_strategies_trading(id int, user_id int);
            CREATE TEMP TABLE qd_run_shares(strategy_id int PRIMARY KEY, owner_id int, token_hash text,
                alias_hash text, referral_code text, preferences jsonb, captured_at timestamptz, expires_at timestamptz);
            CREATE TEMP TABLE qd_run_public_frames(strategy_id int REFERENCES qd_run_shares ON DELETE CASCADE,
                captured_at timestamptz DEFAULT now(), payload jsonb);
            INSERT INTO qd_strategies_trading VALUES(1, 2);
            INSERT INTO qd_run_shares VALUES(1,2,%s,NULL,'ref','{"delay":15}',NULL,NULL);
        """, (service._token_hash(token),))
        ddl = (Path(__file__).parents[1] / "migrations/20261225_run_public_blocks.sql").read_text()
        cur.execute(ddl)
        cur.execute(ddl)
        row = dict(strategy_id=1, referral_code="ref", preferences=dict(fields=["trades"], delay=15))
        fills = [dict(price=i) for i in range(1092, 0, -1)]
        publish = Mock(side_effect=lambda *_: dict(trades=fills, curve=[[1, 2], [2, 3]]))
        monkeypatch.setattr(service, "snapshot", publish)
        service._capture(cur, row)
        assert service.read_public(token)["pending"]
        cur.execute("UPDATE qd_run_public_frames SET captured_at=now()-interval '16 minutes'")
        fills.insert(0, dict(price=9999))
        service._capture(cur, row)
        visible = service.read_public(token)
        assert visible["trades"] == fills[1:] and visible["curve"] == [[1, 2], [2, 3]]
        for _ in range(100):
            assert service.read_public(token, visible["historyId"])["reuseHistory"]
        assert publish.call_count == 2
        cur.execute("SELECT count(*) AS n FROM qd_run_public_frames")
        assert cur.fetchone()["n"] == 2
        # Only the final trade block changed. Both delayed frames reuse the same curve.
        cur.execute("""SELECT count(*) FILTER (WHERE payload @> '{"curve":[[1,2]]}') AS curves,
                              count(*) AS total FROM qd_run_public_blocks""")
        assert cur.fetchone() == {"curves": 1, "total": 5}
        assert service.read_public("y" * 43) is None
        cur.execute("""UPDATE qd_run_shares SET preferences='{"delay":0}';
                       UPDATE qd_run_public_frames SET captured_at=captured_at-interval '1 minute'""")
        row["preferences"]["delay"] = 0
        service._capture(cur, row)
        assert service.read_public(token, visible["historyId"])["trades"] == fills
        cur.execute("SELECT count(*) AS n FROM qd_run_public_frames")
        assert cur.fetchone()["n"] == 1
        cur.execute("SELECT count(*) AS n FROM qd_run_public_blocks")
        assert cur.fetchone()["n"] == 4
        cur.execute("UPDATE qd_run_shares SET expires_at=now()")
        assert service.read_public(token) is None
        cur.execute("DELETE FROM qd_run_shares")
        cur.execute("SELECT count(*) AS n FROM qd_run_public_blocks")
        assert cur.fetchone()["n"] == 0
    finally:
        db.close()
