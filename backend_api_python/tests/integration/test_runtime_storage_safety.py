"""Exercise lifecycle and storage boundaries against the actual PostgreSQL dialect."""

import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.commands.compact_backtest_history import compact_one
from app.services import storage_maintenance as maintenance
from app.services.event_inbox import EventInboxRepository
from app.services.strategy import StrategyService
from app.services.strategy_command_repository import StrategyCommandRepository
from app.services.strategy_event_subscriptions import StrategyEventSubscriptionRepository
from app.services.strategy_runtime.bindings import account_in_use, lock_account
from app.services.strategy_runtime.health import _load_runtime_leases
from app.utils import agent_jobs, db_postgres as pg
from app.utils.strategy_runtime_logs import append_strategy_log
from app.utils.trading_venue_visibility import TRADING_VENUE_IDS


@pytest.fixture
def ledger(monkeypatch):
    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set QD_TEST_POSTGRES_DSN to an isolated initialized PostgreSQL")
    import psycopg2
    from psycopg2.pool import ThreadedConnectionPool

    schema = "runtime_storage_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    tables = (
        "qd_storage_policy qd_storage_daily qd_strategy_logs qd_strategy_notifications qd_event_inbox "
        "qd_backtest_runs qd_backtest_equity_points qd_agent_jobs qd_strategies_trading "
        "qd_exchange_credentials qd_strategy_runtime_leases qd_strategy_event_subscriptions strategy_runs "
        "strategy_runtime_state qd_strategy_commands qd_strategy_positions pending_orders qd_grid_resting_orders "
        "qd_quick_trades strategy_order_intents qd_strategy_trades"
    )
    with admin.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {schema}")
        for table in tables.split():
            cur.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING DEFAULTS INCLUDING INDEXES)")
    pool = ThreadedConnectionPool(1, 4, dsn, options=f"-c search_path={schema}")
    monkeypatch.setattr(pg, "_get_connection_pool", lambda: pool)
    monkeypatch.setattr(pg, "_acquire_conn_with_wait", lambda p: p.getconn())

    def query(statement, params=()):
        with pg.get_pg_connection() as db:
            cur = db.cursor()
            cur.execute(statement, params)
            rows = cur.fetchall() if statement.strip().upper().startswith("SELECT") else []
            db.commit()
            cur.close()
            return rows

    try:
        yield query
    finally:
        pool.closeall()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def test_marketplace_launch_and_sync_use_the_purchase_not_an_instrument_copy(ledger):
    from app.services.community_service import CommunityService

    for table in ("qd_script_sources", "qd_script_source_versions"):
        ledger(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS INCLUDING INDEXES)")
    legacy = json.dumps({"marketplace_adaptation": {"requires_backtest": True}})
    ledger(
        """INSERT INTO qd_script_sources (id, user_id, source_marketplace_indicator_id, name, code, metadata)
           VALUES (41, 7, 8, 'Purchase', 'original', '{}'),
                  (42, 7, 8, 'Copy', 'adapted', ?),
                  (43, 7, 8, 'Edited copy', 'edited', '{}'),
                  (44, 9, 8, 'Other buyer', 'other', '{}'),
                  (45, 7, 9, 'Other listing', 'other', NULL)""",
        (json.dumps({"marketplace_adaptation": {"requires_backtest": False}}),),
    )
    ledger(
        """INSERT INTO qd_script_source_versions (source_id, user_id, version_no, metadata)
           VALUES (43, 7, 1, ?), (43, 7, 2, '{}')""",
        (legacy,),
    )
    find = CommunityService._find_purchased_script
    with pg.get_pg_connection() as db:
        cur = db.cursor()
        assert find(cur, 7, 8) == {"id": 41}
        assert find(cur, 7, 8, with_code=True) == {"id": 41, "code": "original", "metadata": {}}
        assert find(cur, 7, 9) == {"id": 45}
        cur.execute("DELETE FROM qd_script_sources WHERE id = 41")
        assert find(cur, 7, 8) is None
        cur.close()


@pytest.mark.parametrize("market,symbol", [("USStock", "AAPL"), ("Crypto", "BTC/USDT")])
def test_managed_sources_are_private_to_their_run(ledger, monkeypatch, market, symbol):
    from app.routes.backtest_center import _source
    from app.services.ai_investment import save
    from app.services.script_source import get_script_source_service
    from app.services.strategy_assets import get_strategy_asset_service
    from app.services.strategy_v2.deployment import StrategyV2ContractError, get_strategy_v2_deployment_service
    from app.services.trading_executor import TradingExecutor

    for table in ("qd_script_sources", "qd_script_source_versions"):
        ledger(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS INCLUDING INDEXES)")
    monkeypatch.setattr("app.services.copilot_agent.model_context.resolve", lambda model: {"channel": {"id": "test"}})
    created = save(7, {
        "name": "Identical", "model": "test", "market": market, "symbols": [symbol],
        "capital": 10000, "mode": "signal", "frequency": "adaptive", "stop": 4, "take": 8,
    })
    run = ledger("SELECT * FROM qd_strategies_trading WHERE id=%s", (created["id"],))[0]
    config = run["trading_config"]
    assert config["ai_investment"]["market"] == market
    source_id, version_id = config["script_source_id"], config["script_source_version_id"]
    sources = get_script_source_service()
    managed = sources.get_source(source_id, user_id=7, managed=True)
    assert managed["template_key"] == "ai_investment"
    assert sources.get_source(source_id, user_id=8, managed=True) is None
    assert sources.get_source(source_id, user_id=7) is None
    assert sources.list_versions(source_id, 7) == (False, [])
    assert not sources.update_source(source_id, 7, {"name": "Changed"})
    assert not sources.restore_version(version_id, 7)
    assert not sources.delete_source(source_id, 7)

    ordinary = sources.create_source({"user_id": 7, "name": "Identical", "code": managed["code"]})
    assert [s["id"] for s in sources.list_sources(7)] == [ordinary]
    assert [s["source_id"] for s in get_strategy_asset_service().list_assets(7)] == [ordinary]
    assert sources.get_source(ordinary, user_id=7, managed=True) is None
    with pytest.raises(ValueError, match="runtimeConfigInvalid"):
        sources.update_source(ordinary, 7, {"templateKey": "ai_investment"})
    with pytest.raises(StrategyV2ContractError, match="sourceNotFound"):
        get_strategy_v2_deployment_service().save(user_id=7, payload={"sourceId": source_id, "managed": True})
    with pytest.raises(ValueError, match="sourceNotFound"):
        _source({"sourceId": source_id, "code": "pass"}, 7)
    assert _source({"sourceId": ordinary}, 7)[1] == ordinary
    assert TradingExecutor._load_source(run) == (version_id, managed["code"].strip())


def busy():
    with pg.get_pg_connection() as db:
        cur = db.cursor()
        assert lock_account(cur, 7, 42, removing=True)
        result = account_in_use(cur, 7, 42)
        db.rollback()
        cur.close()
        return result


@pytest.mark.parametrize("venue", TRADING_VENUE_IDS)
def test_account_dependencies_protect_strategy_manual_and_grid_exits(ledger, venue):
    ledger("INSERT INTO qd_exchange_credentials (id,user_id,exchange_id,encrypted_config) VALUES (42,7,%s,'')",
           (venue,))
    ledger("""INSERT INTO qd_strategies_trading(id,user_id,strategy_name,execution_mode,status,exchange_config)
              VALUES (928,7,'test','live','running','{"credential_id":42}')""")
    assert busy()
    ledger("UPDATE qd_strategies_trading SET status='stopped'")
    assert not busy()
    ledger("""INSERT INTO qd_strategy_positions(user_id,strategy_id,size,market_type) VALUES (7,928,1,'spot')""")
    assert busy()
    ledger("UPDATE qd_strategy_positions SET position_state='exit_residual'")
    assert not busy()
    ledger("""INSERT INTO pending_orders(user_id,strategy_id,execution_mode,symbol,signal_type,status,idempotency_key)
              VALUES (7,928,'live','X','close_long','syncing','key')""")
    assert busy()
    ledger("UPDATE pending_orders SET status='cancelled', filled=1, exchange_order_id='partial'")
    assert busy()
    ledger("INSERT INTO qd_strategy_trades(strategy_id,user_id,amount,pending_order_id) SELECT 928,7,1,id FROM pending_orders")
    assert not busy()
    ledger("""INSERT INTO qd_quick_trades(user_id,credential_id,status,raw_result)
              VALUES (7,42,'filled','{"protection_status":"dispatching"}')""")
    assert busy()
    for status, protected, expected in (("dispatching", 0, True), ("pending_fill", 0, True),
                                        ("attached", 1, True), ("attached", 2, False)):
        metadata = {"protection_status": status, "protected_filled_qty": protected}
        ledger("UPDATE qd_quick_trades SET filled_amount=2,raw_result=%s", (json.dumps({"_quick_trade": metadata}),))
        assert busy() is expected
    ledger("UPDATE qd_quick_trades SET raw_result='{}'")
    ledger("""INSERT INTO qd_grid_resting_orders(strategy_id,symbol,purpose,side,price,reduce_only)
              VALUES (928,'X','exit','sell',25,true)""")
    assert busy()
    ledger("UPDATE qd_grid_resting_orders SET status='cancelled'")
    assert not busy()


def test_start_and_credential_removal_serialize_without_blocking_stop(ledger):
    from psycopg2.errors import LockNotAvailable

    ledger("INSERT INTO qd_exchange_credentials (id,user_id,exchange_id,encrypted_config) VALUES (42,7,'ibkr','')")
    with pg.get_pg_connection() as start, pg.get_pg_connection() as removal:
        first, second = start.cursor(), removal.cursor()
        assert lock_account(first, 7, 42)
        second.execute("SET LOCAL lock_timeout='100ms'")
        with pytest.raises(LockNotAvailable):
            lock_account(second, 7, 42, removing=True)
        removal.rollback()
        start.commit()
        assert lock_account(second, 7, 42, removing=True)
        second.execute("DELETE FROM qd_exchange_credentials WHERE id=42")
        removal.commit()
        assert not lock_account(first, 7, 42)
        first.close()
        second.close()
    ledger("""INSERT INTO qd_strategies_trading(id,user_id,strategy_name,execution_mode,status,exchange_config)
              VALUES (928,7,'test','live','running','{"credential_id":42}')""")
    service = StrategyService()
    assert service.update_strategy_status(928, "stopped", user_id=7)
    with pytest.raises(ValueError, match="strategyV2.credentialRequired"):
        service.update_strategy_status(928, "running", user_id=7)
    assert ledger("SELECT status FROM qd_strategies_trading")[0]["status"] == "stopped"


def test_missing_binding_and_epoch_scoped_retry(ledger):
    ledger("""INSERT INTO qd_strategies_trading(id,user_id,strategy_name,execution_mode,status,desired_runtime_epoch,
              exchange_config) VALUES (928,7,'test','live','running',2,'{"credential_id":"91"}')""")
    ledger("""INSERT INTO qd_strategy_event_subscriptions(strategy_id,event_type,partition_key,timeframe,strategy_shard)
              VALUES (928,'market.bar.closed.v1','example','1d',32)""")
    ledger("INSERT INTO qd_exchange_credentials(id,user_id,exchange_id,encrypted_config) VALUES (91,8,'gate','')")
    subscriptions = StrategyEventSubscriptionRepository()
    assert not subscriptions.unready_strategy_ids()
    assert not subscriptions.strategy_ids_for_event("market.bar.closed.v1", "example")
    health = {928: {}}
    _load_runtime_leases(health, "%s", [928])
    assert health[928]["startup_reason"] == "strategyV2.credentialRequired"
    assert not health[928]["runtime_lease_active"]
    ledger("""INSERT INTO qd_strategy_runtime_leases(strategy_id,owner_id,lease_expires_at)
              VALUES(928,'current',NOW()+INTERVAL '1 minute')""")
    assert subscriptions.strategy_ids_for_event("market.bar.closed.v1", "example") == [928]
    ledger("DELETE FROM qd_strategy_runtime_leases")
    ledger("UPDATE qd_exchange_credentials SET user_id=7")
    assert subscriptions.unready_strategy_ids() == [928]
    assert subscriptions.strategy_ids_for_event("market.bar.closed.v1", "example") == [928]
    repo = StrategyCommandRepository()
    repo.defer_exchange_start(928, epoch=2, seconds=60, reason="strategyRuntime.startFailed", failures=2)
    assert not subscriptions.unready_strategy_ids()
    _load_runtime_leases(health, "%s", [928])
    assert health[928]["startup_reason"] == "strategyRuntime.startFailed"
    ledger("UPDATE qd_strategies_trading SET desired_runtime_epoch=3")
    assert subscriptions.unready_strategy_ids() == [928]


def test_dry_run_verified_backup_and_replay_safe_job_reference(ledger, tmp_path):
    ledger("INSERT INTO qd_backtest_runs(id,user_id,source_id) VALUES (1,7,1)")
    ledger("""INSERT INTO qd_backtest_equity_points(run_id,point_index,point_time,point_value)
              SELECT 1,n,n::text,CASE n WHEN 678 THEN 99999 WHEN 679 THEN -5 ELSE n END
              FROM generate_series(1,1200) AS n""")
    assert compact_one(0)["eligible"] >= 688
    assert ledger("SELECT COUNT(*) AS n FROM qd_backtest_equity_points")[0]["n"] == 1200
    backup = tmp_path / "curve-1.json.gz"
    backup.write_bytes(b"corrupt")
    with pytest.raises(OSError):
        compact_one(0, backup=tmp_path)
    backup.unlink()
    compact_one(0, backup=tmp_path)
    remaining = ledger("SELECT point_index FROM qd_backtest_equity_points")
    assert len(remaining) <= 512 and {1, 678, 679, 1200} <= {r["point_index"] for r in remaining}
    assert compact_one(1) is None
    data = {"executions": [{"price": 23}], "closedTrades": [{"qty": 4}]}
    ledger("""UPDATE qd_backtest_runs SET result_compacted=true, result_json=%s""",
           (json.dumps({**data, "sourceSnapshot": {"code": "private"}}),))
    ledger("""INSERT INTO qd_agent_jobs(job_id,user_id,kind,status)
              VALUES ('owned',7,'backtest','running'),('foreign',8,'backtest','running')""")
    result = {**data, "runId": 1, "closedTrades": [{"qty": 5}]}
    for name in ("owned", "foreign"):
        assert agent_jobs._set_result(name, result)
        assert agent_jobs.get_job_for_worker(name)["result"] == result
    assert agent_jobs.get_job("owned", user_id=7)["result"] == result
    assert not agent_jobs.get_job("owned", user_id=8)
    stored = {r["job_id"]: r["result"] for r in ledger("SELECT job_id,result FROM qd_agent_jobs")}
    assert "executions" not in stored["owned"] and stored["foreign"] == result
    ledger("UPDATE qd_agent_jobs SET result=%s WHERE job_id='owned'", (json.dumps(result),))
    preview = compact_one(0, jobs=True)
    assert preview["eligible"] == 1
    assert compact_one(0, jobs=True, backup=tmp_path) == preview
    assert agent_jobs.get_job("owned", user_id=7)["result"] == result
    assert compact_one(0, jobs=True, backup=tmp_path)["eligible"] == 0


def test_retention_keeps_trade_audit_risk_and_replay_keys(ledger):
    ledger("INSERT INTO qd_strategies_trading(id,strategy_name) VALUES (1,'demo')")
    for level in ("info", "warning", "trade", "audit", "error", "signal"):
        for _ in range(2):
            append_strategy_log(1, level, "unchanged")
    logs = ledger("SELECT * FROM qd_strategy_logs")
    assert len(logs) == 10 and logs[0]["repeat_count"] == 2
    ledger("""UPDATE qd_strategy_logs SET timestamp=NOW()-INTERVAL '120 days',last_seen_at=NULL""")
    ledger("""INSERT INTO qd_strategy_notifications(signal_type,is_read,created_at)
              SELECT v, r, NOW()-INTERVAL '120 days' FROM unnest(ARRAY['notice','close_long','security_login']) v
              CROSS JOIN generate_series(0,1) r""")
    ledger("""INSERT INTO qd_event_inbox(consumer_group,event_id,event_type,status,partition_key,result_json,updated_at)
              SELECT 'group',s,'strategy.runtime.prepare.v1',s,'key','{"value":1}',NOW()-INTERVAL '120 days'
              FROM unnest(ARRAY['dead','completed','processing','failed']) s""")
    ledger("""INSERT INTO qd_agent_jobs(job_id,user_id,kind,status,request,result,finished_at)
              VALUES ('temp',1,'backtest','succeeded','{"persist":false}','{"equityCurve":[1]}',NOW()-INTERVAL '1 year'),
                     ('legacy',1,'backtest','succeeded','{}','{"equityCurve":[1]}',NOW()-INTERVAL '1 year')""")
    assert maintenance.maintain_storage()["status"] == "preview"
    assert len(ledger("SELECT * FROM qd_strategy_logs")) == 10
    assert maintenance.overview()["estimates"]["info"] > 0
    maintenance.save_policy({**maintenance.DEFAULTS, "enabled": True, "temporary": 30}, 1)
    result = maintenance.maintain_storage()
    assert result["status"] == "completed"
    assert len(ledger("SELECT * FROM qd_strategy_notifications")) == 5
    assert sorted(r["level"] for r in ledger("SELECT level FROM qd_strategy_logs")) == ["audit"]*2 + ["trade"]*2
    inbox = ledger("SELECT * FROM qd_event_inbox")
    assert len(inbox) == 4
    for state in ("completed", "dead"):
        event = SimpleNamespace(event_id=state, event_type="strategy.runtime.prepare.v1", partition_key="key")
        claim = EventInboxRepository().claim(consumer_group="group", event=event, owner_id="other", lease_seconds=30)
        assert claim.state == state and claim.attempts == 1
    for event in inbox:
        assert bool(event["result_json"]) == (event["status"] in ("processing", "failed"))
    jobs = {r["job_id"]: r["result"] for r in ledger("SELECT job_id,result FROM qd_agent_jobs")}
    assert jobs["temp"] == {"expired": True} and jobs["legacy"] == {"equityCurve": [1]}
    assert sum(maintenance.maintain_storage()["rows"].values()) == 0
    assert maintenance.overview()["last"]["stats"]["status"] == "completed"


def test_table_maintenance_is_opt_in_and_preserves_existing_tuning(ledger):
    from app.commands.storage_upkeep import maintain_table
    from psycopg2.extras import RealDictCursor
    import psycopg2

    schema = ledger("SELECT current_schema() AS name")[0]["name"]
    db = psycopg2.connect(os.environ["QD_TEST_POSTGRES_DSN"], cursor_factory=RealDictCursor,
                          options=f"-c search_path={schema}")
    try:
        db.autocommit = True
        with db.cursor() as cur:
            cur.execute("ALTER TABLE qd_strategy_logs SET (autovacuum_vacuum_scale_factor=0.01)")
            snapshot = maintain_table(cur, "qd_strategy_logs")
            assert not any("idx_retention" in index for index in snapshot["indexes"])
            for table in ("qd_strategy_logs", "qd_strategy_notifications", "qd_event_inbox"):
                updated = maintain_table(cur, table, tune=True, index=True, vacuum=True)
                assert any("idx_retention" in index for index in updated["indexes"])
            assert "autovacuum_vacuum_scale_factor=0.01" in maintain_table(cur, "qd_strategy_logs")["reloptions"]
    finally:
        db.close()
