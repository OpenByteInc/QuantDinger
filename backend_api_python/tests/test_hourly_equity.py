from datetime import datetime, timedelta, timezone
import os
from unittest.mock import Mock

import pytest

from app.services import strategy_daily_pnl as pnl
from app.services.run_share_curve import public_curve
from app.services.strategy_v2.storage import compact_backtest_result, load_legacy_equity_curve


@pytest.mark.parametrize("zone,stamp,expected", [
    ("Asia/Shanghai", "2026-08-01T16:01", "2026-08-01T16:00"),
    ("Asia/Kolkata", "2026-08-01T18:31", "2026-08-01T18:30"),
    ("Asia/Kathmandu", "2026-08-01T18:16", "2026-08-01T18:15"),
    ("America/New_York", "2026-11-01T05:03", "2026-11-01T05:00"),
    ("America/New_York", "2026-11-01T06:03", "2026-11-01T06:00"),
])
def test_hourly_capture_uses_local_hour_boundaries(zone, stamp, expected):
    assert pnl._hour_start(datetime.fromisoformat(stamp), zone) == datetime.fromisoformat(expected)


def test_running_chart_thins_after_performance_calculation():
    from app.routes.strategy_ledger_routes import _hourly_equity_curve, _strategy_performance_summary

    curve = [{"time": i * 60, "equity": 100} for i in range(1440)]
    curve[12]["equity"], curve[14]["equity"], curve[-1]["equity"] = 200, 50, 120
    points = _hourly_equity_curve(curve)
    assert points == [curve[0], curve[12], curve[14], *curve[60::60], curve[-1]]
    summary = _strategy_performance_summary(100, curve)
    assert _strategy_performance_summary(100, points) == summary
    assert summary["latest_equity"] == 120
    assert summary["max_drawdown_pct"] == 75
    curve[-1]["equity"] = 0
    assert _strategy_performance_summary(100, _hourly_equity_curve(curve))["latest_equity"] == 0


def test_negative_equity_does_not_exaggerate_drawdown_after_sampling():
    from app.routes.strategy_ledger_routes import _hourly_equity_curve, _strategy_performance_summary

    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    values = [100, 125, 110, -50, 200, -90, 150]
    minutes = [0, 5, 10, 60, 65, 120, 180]
    live = [dict(time=m * 60, equity=v) for m, v in zip(minutes, values)]
    result = compact_backtest_result({
        "initialCapital": 100,
        "equityCurve": [dict(time=(start + timedelta(minutes=m)).isoformat(), value=v)
                        for m, v in zip(minutes, values)],
    })
    saved = [dict(equity=p["value"]) for p in result["equityCurve"]]
    for points in (live, _hourly_equity_curve(live), saved):
        assert _strategy_performance_summary(100, points)["max_drawdown_pct"] == 145


def test_share_reuses_durable_marks_and_never_caches_transient_price():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    marks = [dict(id=i + 1, captured_at=start + timedelta(minutes=i * 5),
                  equity=value, initial_capital=100) for i, value in enumerate([100, 200, 50])]
    cur = Mock()
    cur.fetchall.return_value = marks
    first, dd = public_curve(cur, 301, 402, 100, 400, start + timedelta(minutes=20))
    assert dd == 75 and len(first) == 2
    reset = dict(id=4, captured_at=start + timedelta(minutes=25), equity=20, initial_capital=20)
    cur.fetchall.return_value = [marks[-1], reset]
    next_points, dd = public_curve(cur, 301, 402, 20, 21, start + timedelta(minutes=30))
    assert cur.execute.call_args.args[1][-1] == 3
    assert len(next_points) == 3 and next_points[-1][1] == 5
    assert dd == 75 and first[-1] not in next_points
    cur.fetchall.return_value = []
    other, dd = public_curve(cur, 301, 403, 100, 100, start + timedelta(minutes=35))
    assert len(other) == 1 and dd == 0
    cleared, dd = public_curve(cur, 301, 402, 100, 100, start + timedelta(minutes=35))
    assert len(cleared) == 1 and dd == 0


@pytest.fixture
def pg():
    dsn = os.getenv("TEST_AI_USAGE_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    import psycopg2
    from psycopg2.extras import RealDictCursor

    db = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        with db.cursor() as cur:
            cur.execute("SET LOCAL search_path TO pg_temp")
            yield cur
    finally:
        db.close()


def test_postgres_hourly_capture_survives_restart_and_handles_capital_changes(pg, monkeypatch):
    import psycopg2

    pg.execute("""
        CREATE TEMP TABLE qd_users (id int, timezone text);
        CREATE TEMP TABLE qd_strategies_trading (id int, user_id int, initial_capital numeric);
        CREATE TEMP TABLE qd_strategy_equity_snapshots (
            id bigserial, user_id int, strategy_id int, initial_capital numeric, captured_at timestamp,
            equity numeric, realized_pnl numeric, unrealized_pnl numeric, basis_reason text
        );
        INSERT INTO qd_users VALUES (42, 'Asia/Kathmandu');
        INSERT INTO qd_strategies_trading VALUES (900, 42, 100);
    """)
    row = dict(status="running", initial_capital=100, equity=105, realized_net=3, unrealized=2)
    ledger = Mock(return_value={900: row})
    monkeypatch.setattr(pnl, "_load_current_equity", ledger)
    other = psycopg2.connect(os.environ["TEST_AI_USAGE_DSN"])
    try:
        with other.cursor() as owner:
            owner.execute("SELECT pg_advisory_xact_lock(hashtextextended('equity-hour:900', 0))")
            pnl._capture_if_due(pg, 900)
            ledger.assert_not_called()
    finally:
        other.close()
    for _ in range(12):
        pnl._capture_if_due(pg, 900)
    ledger.assert_called_once_with([900], user_id=42)
    pg.execute("UPDATE qd_strategy_equity_snapshots SET captured_at = captured_at - interval '1 hour'")
    pnl._capture_if_due(pg, 900)
    pg.execute("UPDATE qd_strategies_trading SET initial_capital=200")
    row.update(initial_capital=200, equity=205)
    pnl._capture_if_due(pg, 900)
    pnl._capture_if_due(pg, 900)
    pg.execute("SELECT equity, basis_reason FROM qd_strategy_equity_snapshots ORDER BY id")
    assert [(r["equity"], r["basis_reason"]) for r in pg.fetchall()] == [
        (105, ""), (105, ""), (205, "capital_change"),
    ]
    pg.execute("SELECT NOW() + INTERVAL '1 second' AS cutoff")
    cutoff = pg.fetchone()["cutoff"]
    points, dd = public_curve(pg, 900, 42, 200, 207, cutoff)
    assert len(points) == 4 and dd == 0
    assert public_curve(pg, 900, 42, 200, 207, cutoff) == (points, dd)


def test_postgres_legacy_points_preserve_both_ends(pg):
    pg.execute("""
        CREATE TEMP TABLE qd_backtest_equity_points
            (run_id int, point_index int, point_time text, point_value numeric);
        INSERT INTO qd_backtest_equity_points SELECT 1, n, n::text, n FROM generate_series(1, 10000) n;
    """)
    points = load_legacy_equity_curve(pg, 1)
    assert len(points) <= 512
    assert points[0]["value"] == 1 and points[-1]["value"] == 10000
