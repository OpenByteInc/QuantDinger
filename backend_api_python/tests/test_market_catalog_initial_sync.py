"""Initial market catalog synchronization tests."""

from __future__ import annotations

import pytest


class _CatalogCursor:
    def __init__(self, row):
        self.row = row

    def execute(self, _query):
        assert "status IN ('success', 'partial')" in _query
        return None

    def fetchone(self):
        return self.row

    def close(self):
        return None


class _CatalogConnection:
    def __init__(self, row):
        self.row = row

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def cursor(self):
        return _CatalogCursor(self.row)


def test_initial_sync_starts_when_catalog_is_not_initialized(monkeypatch):
    from app.services import market_catalog_sync

    monkeypatch.setenv("MARKET_CATALOG_AUTO_SYNC", "true")
    monkeypatch.delenv("PYTHON_API_DEBUG", raising=False)
    monkeypatch.setattr(market_catalog_sync, "_market_catalog_is_initialized", lambda: False)
    monkeypatch.setattr(
        market_catalog_sync,
        "start_market_catalog_sync",
        lambda trigger: {"started": True, "run_id": 41, "trigger": trigger},
    )

    result = market_catalog_sync.start_market_catalog_sync_on_boot()

    assert result == {"started": True, "run_id": 41, "trigger": "startup"}


def test_initial_sync_skips_an_initialized_catalog(monkeypatch):
    from app.services import market_catalog_sync

    monkeypatch.setenv("MARKET_CATALOG_AUTO_SYNC", "true")
    monkeypatch.delenv("PYTHON_API_DEBUG", raising=False)
    monkeypatch.setattr(market_catalog_sync, "_market_catalog_is_initialized", lambda: True)
    monkeypatch.setattr(
        market_catalog_sync,
        "start_market_catalog_sync",
        lambda trigger: (_ for _ in ()).throw(AssertionError(f"unexpected sync: {trigger}")),
    )

    result = market_catalog_sync.start_market_catalog_sync_on_boot()

    assert result == {"started": False, "reason": "already_initialized"}


def test_initial_sync_respects_disabled_setting(monkeypatch):
    from app.services import market_catalog_sync

    monkeypatch.setenv("MARKET_CATALOG_AUTO_SYNC", "false")
    monkeypatch.setattr(
        market_catalog_sync,
        "_market_catalog_is_initialized",
        lambda: (_ for _ in ()).throw(AssertionError("database should not be queried")),
    )

    result = market_catalog_sync.start_market_catalog_sync_on_boot()

    assert result == {"started": False, "reason": "disabled"}


def test_catalog_schema_version_is_recorded_for_upgrade_detection(monkeypatch):
    from app.services import market_catalog_sync
    from app.services import symbol_master_sync
    from app.services import fundamental_sync
    monkeypatch.setattr(fundamental_sync, "query", lambda sql: None)
    monkeypatch.setattr(symbol_master_sync, "sync_symbol_master", lambda markets: {market: {"ok": True, "rows": 1, "upserted": 1} for market in markets})

    completed = {}
    monkeypatch.setattr(
        market_catalog_sync,
        "fetch_crypto_symbols_with_diagnostics",
        lambda: ([], []),
    )
    monkeypatch.setattr(
        market_catalog_sync,
        "reclassify_stored_equity_products",
        lambda: 0,
    )
    monkeypatch.setattr(
        market_catalog_sync,
        "_finish_run",
        lambda run_id, status, result: completed.update(
            run_id=run_id, status=status, result=result,
        ),
    )

    market_catalog_sync._run_sync(17)

    assert completed["status"] == "success"
    assert {item['market_type'] for item in completed['result']['contexts']} == {'HKStock', 'USStock', 'Futures'}
    assert completed["result"]["catalog_schema_version"] == (
        market_catalog_sync.MARKET_CATALOG_SCHEMA_VERSION
    )


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"active_crypto": 10, "latest_success_result": {"rows": 10}}, False),
        ({
            "active_crypto": 10,
            "latest_success_result": {"catalog_schema_version": 2},
        }, False),
        ({
            "active_crypto": 0,
            "latest_success_result": {"catalog_schema_version": 2},
        }, False),
        ({
            "active_crypto": 10,
            "latest_success_result": {"catalog_schema_version": 4},
        }, True),
    ],
)
def test_initialized_catalog_requires_current_schema(monkeypatch, row, expected):
    from app.services import market_catalog_sync

    monkeypatch.setattr(
        market_catalog_sync,
        "get_db_connection",
        lambda: _CatalogConnection(row),
    )

    assert market_catalog_sync._market_catalog_is_initialized() is expected


@pytest.mark.parametrize("failure_stage", ["fetch", "write", "reconcile", None])
def test_sync_failures_preserve_completed_source_results(monkeypatch, failure_stage):
    from app.services import fundamental_sync, market_catalog_sync, symbol_master_sync

    completed = {}
    contexts = [
        {"exchange": "okx", "market_type": "spot", "ok": True, "rows": 2},
        {"exchange": "binance", "market_type": "spot", "ok": False, "error": "HTTP 451", "rows": 0},
    ]

    def fail_at(stage, value):
        if failure_stage == stage:
            raise RuntimeError(f"{stage} unavailable")
        return value

    monkeypatch.setattr(market_catalog_sync, "fetch_crypto_symbols_with_diagnostics",
                        lambda: fail_at("fetch", ([{}, {}], contexts)))
    monkeypatch.setattr(market_catalog_sync, "upsert_symbol_master", lambda rows: fail_at("write", len(rows)))
    monkeypatch.setattr(symbol_master_sync, "sync_symbol_master",
                        lambda markets: {m: {"ok": True, "upserted": 3, "rows": 3} for m in markets})
    monkeypatch.setattr(market_catalog_sync, "reclassify_stored_equity_products", lambda: 4)
    monkeypatch.setattr(fundamental_sync, "query", lambda sql: fail_at("reconcile", None))
    monkeypatch.setattr(market_catalog_sync, "_finish_run",
                        lambda run_id, status, result: completed.update(id=run_id, status=status, result=result))

    market_catalog_sync._run_sync(23)

    result = completed["result"]
    assert completed["status"] == ("failed" if failure_stage else "partial")
    if failure_stage:
        assert result["error"] == f"{failure_stage} unavailable"
    else:
        assert "error" not in result
    assert result["contexts_total"] == (0 if failure_stage == "fetch" else 2 if failure_stage == "write" else 5)
    assert result["contexts_failed"] == (0 if failure_stage == "fetch" else 1)
    assert result["upserted"] == (0 if failure_stage in {"fetch", "write"} else 11)
    if failure_stage == "reconcile":
        assert result["contexts_succeeded"] == 4
        assert result["reclassified"] == 4
        assert result["contexts"][1]["error"] == "HTTP 451"


def test_equity_reconciliation_upgrade_without_candle_storage():
    """Exercise the shipped SQL against real PostgreSQL in a rollback-only schema."""
    import os
    from pathlib import Path
    from uuid import uuid4

    import psycopg2
    from psycopg2 import sql

    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN required for isolated PostgreSQL test")
    migration = (Path(__file__).parents[1] / "migrations/20261205_market_data_governance.sql").read_text(encoding="utf-8")
    function_sql = "CREATE OR REPLACE FUNCTION qd_reconcile_equity_identity()" + migration.split(
        "CREATE OR REPLACE FUNCTION qd_reconcile_equity_identity()", 1
    )[1]
    conn = psycopg2.connect(dsn, connect_timeout=5)
    try:
        with conn.cursor() as cur:
            schema = "qd_catalog_test_" + uuid4().hex
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
            cur.execute("""
                CREATE TABLE qd_market_assets(id bigint PRIMARY KEY, market text, symbol text, name_zh text, updated_at timestamptz);
                CREATE TABLE qd_universes(id bigint PRIMARY KEY, is_system boolean);
                CREATE TABLE qd_universe_members(universe_id bigint, market text, symbol text, name text, asset_id bigint);
                CREATE TABLE qd_fundamental_snapshots(market text, symbol text, asset_id bigint);
                CREATE TABLE qd_asset_name_observations(asset_id bigint, source text, name text, locale text,
                    PRIMARY KEY(asset_id,source,locale,name));
                CREATE TABLE qd_market_symbol_aliases(market text, symbol text, alias text, is_active int, sort_order int,
                    UNIQUE(market,symbol,alias));
            """)
            for name in ("qd_equity_symbol", "qd_equity_asset"):
                definition = "CREATE OR REPLACE FUNCTION " + name + migration.split("CREATE OR REPLACE FUNCTION " + name, 1)[1].split("$$;", 1)[0] + "$$;"
                cur.execute(definition)
            cur.execute("""
                INSERT INTO qd_market_assets VALUES (1,'HKStock','00700',NULL,NOW());
                INSERT INTO qd_universes VALUES(1,true);
                INSERT INTO qd_universe_members VALUES(1,'HKStock','700.HK','腾讯',NULL);
                INSERT INTO qd_fundamental_snapshots VALUES('HKStock','HK00700',NULL);
            """)
            old_function = function_sql.replace(
                " INSERT INTO qd_asset_name_observations",
                " UPDATE qd_candle_series SET asset_id=qd_equity_asset(market,symbol) WHERE asset_id IS NULL;\n INSERT INTO qd_asset_name_observations",
            ).rsplit("SELECT qd_reconcile_equity_identity();", 1)[0]
            cur.execute(old_function)
            cur.execute("SAVEPOINT before_old_call")
            with pytest.raises(psycopg2.errors.UndefinedTable, match="qd_candle_series"):
                cur.execute("SELECT qd_reconcile_equity_identity()")
            cur.execute("ROLLBACK TO SAVEPOINT before_old_call")

            cur.execute(function_sql)
            cur.execute(function_sql)
            for table in ("qd_universe_members", "qd_fundamental_snapshots"):
                cur.execute(sql.SQL("SELECT asset_id FROM {}").format(sql.Identifier(table)))
                assert cur.fetchone() == (1,)
            cur.execute("SELECT name_zh FROM qd_market_assets")
            assert cur.fetchone() == ("腾讯",)
            cur.execute("SELECT COUNT(*) FROM qd_market_symbol_aliases")
            assert cur.fetchone() == (1,)
            cur.execute("SELECT to_regclass('qd_candle_series')")
            assert cur.fetchone() == (None,)

            # At production catalog sizes, an index scan on market alone is
            # too slow when the reconciliation performs a lookup per snapshot.
            cur.execute("""
                CREATE INDEX idx_equity_asset_symbol ON qd_market_assets(market,qd_equity_symbol(market,symbol));
                INSERT INTO qd_market_assets
                SELECT i + 10, 'USStock', 'T' || lpad(i::text, 6, '0'), NULL, now()
                FROM generate_series(1, 60000) AS i;
                INSERT INTO qd_market_assets VALUES
                    (60011, 'USStock', 'BRK.B', NULL, now()),
                    (60012, 'USStock', 'BRK-B', NULL, now());
                INSERT INTO qd_fundamental_snapshots
                SELECT 'USStock', 'T' || lpad(i::text, 6, '0'), NULL
                FROM generate_series(1, 1200) AS i;
                INSERT INTO qd_fundamental_snapshots VALUES
                    ('USStock', 'BRK.B', NULL),
                    ('USStock', 'UNMATCHED', NULL);
                ANALYZE qd_market_assets;
                SET LOCAL plan_cache_mode = force_generic_plan;
                SET LOCAL statement_timeout = '10s';
            """)
            cur.execute("SELECT qd_reconcile_equity_identity()")
            cur.execute("""
                SELECT count(*) FROM qd_fundamental_snapshots s
                JOIN qd_market_assets a ON a.id = s.asset_id AND a.market = s.market AND a.symbol = s.symbol
                WHERE s.market = 'USStock'
            """)
            assert cur.fetchone() == (1200,)
            cur.execute("""
                SELECT count(*) FROM qd_fundamental_snapshots
                WHERE market = 'USStock' AND asset_id IS NULL
            """)
            assert cur.fetchone() == (2,)
    finally:
        conn.rollback()
        conn.close()
