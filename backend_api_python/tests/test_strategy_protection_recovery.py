import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services.strategy_runtime import protection_recovery as recovery
from app.services.strategy_v2 import OrderIntent, ProtectionState, ProtectionSpec, StrategyV2LiveSession
from app.services.strategy_v2.runtime import MultiAssetSimulationBroker

SYMBOL = "Crypto:ETH/USDT@swap"
KEY = SYMBOL + "::long"
LEG = {"side": "long", "amount": 2, "avg_cost": 3000, "ledger_run": 101,
       "ledger_id": 99, "ledger_credential": 7, "position_side": "long"}
CODE = """
def initialize(context):
    context.set_universe(["Crypto:ETH/USDT@swap"])
    context.subscribe(frequency="1d")
    context.set_metadata(direction_mode="long_only")

def handle_data(context, data):
    pass
"""


def session():
    frame = pd.DataFrame([(3000, 3100, 2900, 3000, 100)], index=pd.date_range("2026-01-01", periods=1),
                         columns=["open", "high", "low", "close", "volume"])
    return StrategyV2LiveSession(code=CODE, frames={SYMBOL: frame}, initial_capital=10000)


def checkpoint(**rules):
    state = ProtectionState.open(symbol=KEY, side="long", entry_price=3000,
                                 spec=ProtectionSpec(stop_loss_pct=0.05, **rules), opened_at="2026-01-01")
    return {"id": 101, "credential_id": 7, "protection": {
        "states": {KEY: state.metadata()}, "specs": {KEY: state.spec.metadata()},
        "ledgerIds": {KEY: "live:99"},
    }}


def recover(previous, leg=LEG):
    live = session()
    continuity = recovery.ProtectionContinuity(42, 102, "live", {})
    continuity.prior = previous
    missing = continuity.prepare(live, {KEY: leg})
    live.synchronize_positions({KEY: leg})
    return live, continuity, missing


@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE strategy_runs(id, strategy_id, user_id, credential_id);
        INSERT INTO strategy_runs VALUES (102, 42, 1, 7);
        CREATE TABLE pending_orders(id, strategy_id, user_id, strategy_run_id, credential_id,
                                    execution_mode, signal_type, market_type, payload_json);
        CREATE TABLE qd_strategy_positions(id, strategy_id, user_id, strategy_run_id, credential_id,
                                           symbol_canonical, market_type, side, size);
        CREATE TABLE qd_strategy_trades(id, strategy_id, user_id, strategy_run_id, credential_id,
                                       symbol_canonical, market_type, type, pending_order_id);
        CREATE TABLE qd_strategy_virtual_positions(id, strategy_id, user_id, strategy_run_id,
                                                   symbol_canonical, market_type, side, size);
        CREATE TABLE qd_strategy_virtual_trades(id, strategy_id, user_id, strategy_run_id,
                                               symbol_canonical, market_type, type, pending_order_id);
    """)

    class Cursor(sqlite3.Cursor):
        def execute(self, sql, params):
            return super().execute(sql.replace("%s", "?"), params)

    @contextmanager
    def connection():
        yield Mock(cursor=lambda: db.cursor(Cursor))

    monkeypatch.setattr(recovery, "get_db_connection", connection)
    try:
        yield db
    finally:
        db.close()


def entry(db, payload='{"protection":{}}', *, mode="live", symbol=SYMBOL, leg_id=99, side="long"):
    prefix = "qd_strategy_virtual" if mode == "signal" else "qd_strategy"
    credential = "" if mode == "signal" else "7,"
    db.execute(f"INSERT INTO {prefix}_positions VALUES (?,42,1,101,{credential}?, 'swap', ?, 2)",
               (leg_id, symbol, side))
    db.execute(f"INSERT INTO {prefix}_trades VALUES (?,42,1,101,{credential}?, 'swap', ?, ?)",
               (leg_id, symbol, "open_" + side, leg_id))
    db.execute("INSERT INTO pending_orders VALUES (?,42,1,101,7,?,?,'swap',?)",
               (leg_id, mode, "open_" + side, payload))


@pytest.mark.parametrize("mode,side", [("live", "long"), ("live", "short"), ("signal", "long")])
def test_signal_exit_without_protection_clears_legacy_warning_on_restart(ledger, mode, side):
    entry(ledger, mode=mode, side=side)
    identity = {SYMBOL: f"{mode}:99"}
    saved = {"protection": {"ledgerIds": identity, "unresolvedLedgerIds": identity}}
    tracker = recovery.ProtectionContinuity(42, 102, mode, saved)
    live = session()
    positions = {SYMBOL: dict(LEG, side=side, position_side="")}
    assert tracker.prepare(live, positions) == []
    assert tracker.unresolved_count(None) == 0
    live.synchronize_positions(positions)
    assert not live.evaluate_protections({SYMBOL: 2000})
    store = Mock()
    tracker.checkpoint(live.session_snapshot(), store, 5)
    assert "unresolvedLedgerIds" not in store.save.call_args.args[0]["protection"]


def test_only_unexpected_missing_rules_warn_and_reopen_is_rechecked(ledger):
    entry(ledger)
    entry(ledger, '{"protection":{"trailing_stop_pct":0.05}}', symbol="other", leg_id=100)
    live = session()
    tracker = recovery.ProtectionContinuity(42, 102, "live", {})
    tracker.prior = {}
    positions = {KEY: LEG, "other": dict(LEG, ledger_id=100)}
    assert tracker.prepare(live, positions) == ["other"]
    assert tracker.unresolved_count(None) == 1
    assert not tracker.prepare(live, positions)
    tracker.prepare(live, {})
    ledger.execute("DELETE FROM qd_strategy_positions WHERE id=99")
    entry(ledger, '{"protection":{"stop_loss_pct":0.05}}', leg_id=101)
    assert tracker.prepare(live, {KEY: dict(LEG, ledger_id=101)}) == [KEY]


@pytest.mark.parametrize("payload", [
    '{}', 'bad', '{"protection":null}', '{"protection":{"take_profit_pct":0.2}}',
    '{"protection":{},"stop_loss_pct":0.05}',
])
def test_absent_invalid_or_enabled_order_rules_do_not_clear_warning(ledger, payload):
    entry(ledger, payload)
    assert recover({})[2] == [KEY]


def test_matching_prior_stop_and_managed_risk_take_precedence_over_order_payload(ledger):
    entry(ledger)
    live, _, missing = recover(checkpoint())
    assert not missing
    assert live.evaluate_protections({SYMBOL: 2780})[0].reason == "stop_loss"
    tracker = recovery.ProtectionContinuity(42, 102, "live", {})
    tracker.prior = {}
    assert tracker.prepare(session(), {KEY: LEG}, managed_risk=Mock()) == [KEY]


def test_entry_lookup_failure_retries_without_spamming_or_reviving_stale_rules(ledger, monkeypatch):
    entry(ledger)
    clock = Mock(return_value=100)
    monkeypatch.setattr(recovery, "monotonic", clock)
    original = recovery._entries_without_rules
    lookup = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(recovery, "_entries_without_rules", lookup)
    live, tracker, missing = recover({})
    assert missing == [KEY] and tracker.unresolved_count(None) == 1
    assert not tracker.prepare(live, {KEY: LEG})
    assert lookup.call_count == 1
    lookup.side_effect = original
    clock.return_value += 31
    assert not tracker.prepare(live, {KEY: LEG})
    assert lookup.call_count == 2 and tracker.unresolved_count(None) == 0
    assert not live.protection_snapshot()["specs"]


def test_closed_or_unlinked_entry_is_not_proof_for_another_position(ledger):
    entry(ledger)
    ledger.execute("INSERT INTO qd_strategy_trades VALUES (100,42,1,101,7,?,'swap','close_long',100)", (SYMBOL,))
    assert recover({})[2] == [KEY]
    ledger.execute("INSERT INTO qd_strategy_trades VALUES (101,42,1,101,7,?,'swap','open_long',101)", (SYMBOL,))
    assert recover({})[2] == [KEY]


def test_protected_add_or_different_account_cannot_mask_missing_protection(ledger):
    entry(ledger)
    ledger.execute("UPDATE strategy_runs SET credential_id=8")
    assert recover({})[2] == [KEY]
    ledger.execute("UPDATE strategy_runs SET credential_id=7")
    ledger.execute("INSERT INTO qd_strategy_trades VALUES (100,42,1,101,7,?,'swap','add_long',100)", (SYMBOL,))
    assert recover({})[2] == [KEY]
    ledger.execute("""INSERT INTO pending_orders VALUES
                    (100,42,1,101,7,'live','add_long','swap','{"protection":{"time_limit_seconds":90}}')""")
    assert recover({})[2] == [KEY]
    ledger.execute("""UPDATE pending_orders SET payload_json='{"protection":{}}' WHERE id=100""")
    assert recover({})[2] == []


@pytest.mark.parametrize("price, reason", [(2780, "stop_loss"), (2950, "time_limit")])
def test_new_run_preserves_stop_and_naive_utc_holding_clock(price, reason):
    live, _, missing = recover(checkpoint(time_limit_seconds=60))
    assert not missing
    assert not live.evaluate_protections({SYMBOL: 2950}, timestamp="2026-01-01T00:00:59Z")
    exits = live.evaluate_protections({SYMBOL: price}, timestamp="2026-01-01T08:01:00+08:00")
    assert [order.reason for order in exits] == [reason]


def test_restore_high_water_mark_and_missing_specs_from_embedded_state():
    prior = checkpoint(trailing_stop_pct=0.05)
    prior["protection"].pop("specs")
    prior["protection"]["states"][KEY].update(highest_price=3500, trailing_active=True)
    live, _, missing = recover(prior)
    assert not missing
    assert KEY in live.protection_snapshot()["specs"]
    assert live.evaluate_protections({SYMBOL: 3300})[0].reason == "trailing_stop"


def test_live_position_clock_starts_at_observation_instead_of_previous_daily_bar():
    live = session()
    live.context.current_dt = pd.Timestamp("2026-01-01")
    live.protection_specs[KEY] = ProtectionSpec(time_limit_seconds=60)
    live.synchronize_positions({KEY: LEG}, observed_at=pd.Timestamp("2026-01-02T12:00:00Z"))
    assert not live.evaluate_protections({SYMBOL: 3000}, timestamp="2026-01-02T12:00:59Z")
    assert live.evaluate_protections({SYMBOL: 3000}, timestamp="2026-01-02T12:01:00Z")[0].reason == "time_limit"


def test_short_trailing_low_and_dst_boundary():
    key = SYMBOL + "::short"
    state = ProtectionState.open(symbol=key, side="short", entry_price=3000,
                                 spec=ProtectionSpec(time_limit_seconds=120, trailing_stop_pct=0.05),
                                 opened_at="2026-11-01T01:59:00-04:00")
    state.lowest_price = 2600
    state.trailing_active = True
    live = session()
    tracker = recovery.ProtectionContinuity(42, 102, "live", {})
    tracker.prior = {"id": 101, "credential_id": 7, "protection": {
        "states": {key: state.metadata()}, "ledgerIds": {key: "live:99"},
    }}
    positions = {key: dict(LEG, side="short", position_side="short")}
    assert not tracker.prepare(live, positions)
    live.synchronize_positions(positions)
    assert not live.evaluate_protections({SYMBOL: 2610}, timestamp="2026-11-01T01:00:00-05:00")
    assert live.evaluate_protections({SYMBOL: 2800}, timestamp="2026-11-01T01:00:01-05:00")[0].reason == "trailing_stop"


@pytest.mark.parametrize("changes", [{"ledger_id": 100}, {"ledger_credential": 8}, {"side": "short"}])
def test_do_not_reuse_same_ticker_for_another_position(changes):
    live, _, missing = recover(checkpoint(), dict(LEG, **changes))
    assert missing == [KEY]
    assert not live.protection_snapshot()["states"]


def test_legacy_snapshot_requires_matching_origin_and_average():
    previous = checkpoint()
    del previous["protection"]["ledgerIds"]
    assert not recover(previous)[2]
    assert recover(previous, dict(LEG, ledger_run=100))[2]
    assert recover(previous, dict(LEG, avg_cost=2700))[2]


@pytest.mark.parametrize("mode", ["live", "signal"])
def test_signal_position_recovery_never_crosses_live_ledger(mode):
    tracker = recovery.ProtectionContinuity(42, 102, "signal", {})
    tracker.prior = checkpoint()
    tracker.prior["protection"]["ledgerIds"][KEY] = f"{mode}:99"
    live = session()
    positions = {KEY: dict(LEG, ledger_credential=0)}
    tracker.prepare(live, positions)
    live.synchronize_positions(positions)
    assert bool(live.evaluate_protections({SYMBOL: 2780})) == (mode == "signal")


def test_closed_leg_cannot_rearm_and_unknown_leg_warns_once():
    live, tracker, _ = recover(checkpoint())
    tracker.prepare(live, {})
    live.synchronize_positions({})
    new = {KEY: dict(LEG, ledger_id=123)}
    assert tracker.prepare(live, new) == [KEY]
    live.synchronize_positions(new)
    assert not tracker.prepare(live, new)
    assert not live.evaluate_protections({SYMBOL: 2780})


def test_missing_protection_remains_visible_after_restart_without_arming_stale_rules():
    live, tracker, missing = recover({})
    assert missing == [KEY]
    store = Mock()
    tracker.checkpoint(live.session_snapshot(), store, 5)
    saved = store.save.call_args.args[0]
    restarted = recovery.ProtectionContinuity(42, 102, "live", saved)
    restarted.prior = checkpoint()
    assert restarted.prepare(live, {KEY: LEG}) == [KEY]
    assert not restarted.prepare(live, {KEY: LEG})
    assert not live.evaluate_protections({SYMBOL: 2780})
    restarted.prepare(live, {})
    restarted.checkpoint(live.session_snapshot(), store, 5)
    assert "unresolvedLedgerIds" not in store.save.call_args.args[0]["protection"]


def test_transient_recovery_error_retries_and_reports_only_uncovered_legs(monkeypatch):
    live, tracker, _ = recover(checkpoint())
    tracker.prior = None
    positions = {KEY: LEG, "other": dict(LEG, ledger_id=104)}
    lookup = Mock(side_effect=[TimeoutError(), {}])
    monkeypatch.setattr(recovery, "previous_protection", lookup)
    assert tracker.prepare(live, positions) == ["other"]
    assert tracker.prepare(live, positions) == ["other"]
    assert not tracker.prepare(live, positions)
    assert lookup.call_count == 2 and KEY in live.protection_snapshot()["states"]


def test_pending_partial_exit_keeps_origin_and_target_across_two_restarts(monkeypatch):
    previous = checkpoint(stop_loss_exit_fraction=0.5)
    first, _, _ = recover(previous)
    order = first.evaluate_protections({SYMBOL: 2780})[0]
    previous["protection"].update(first.protection_snapshot())
    second, tracker, _ = recover(previous)
    assert not second.evaluate_protections({SYMBOL: 2780})
    store = Mock()
    tracker.checkpoint(second.session_snapshot(), store, 5)
    saved = deepcopy(store.save.call_args.args[0])
    assert store.save.call_args.kwargs["min_interval_seconds"] == 0
    third = session()
    third.restore_session_snapshot(saved)
    tracker = recovery.ProtectionContinuity(42, 103, "live", {})
    tracker.prior = {"id": 102, "credential_id": 7, "protection": saved["protection"]}
    tracker.prepare(third, {KEY: LEG})
    service = Mock()
    monkeypatch.setattr(recovery, "OrderIntentService", service)
    service.return_value.statuses_by_client_order_ids.return_value = {
        order.client_order_id: {"status": "cancelled", "filled_quantity": 0.5}
    }
    tracker.reconcile(third)
    service.assert_called_once_with(strategy_id=42, strategy_run_id=101)
    third.synchronize_positions({KEY: dict(LEG, amount=1.5)})
    assert third.evaluate_protections({SYMBOL: 2780})[0].value == 1


@pytest.mark.parametrize("resync", [False, True])
def test_missing_live_state_reattaches_without_resetting_trailing_peak(resync):
    live, _, _ = recover(checkpoint(trailing_stop_pct=0.05))
    assert not live.evaluate_protections({SYMBOL: 3500})
    live.protection_specs.clear()
    live.protection_states.clear()
    if resync:
        live.synchronize_positions({KEY: LEG})
    assert live.evaluate_protections({SYMBOL: 3300})[0].reason == "trailing_stop"
    assert live.protection_snapshot()["states"][KEY]["highest_price"] == 3500


def test_completed_partial_is_not_rearmed_by_another_leg_or_same_run_restart():
    live, tracker, _ = recover(checkpoint(stop_loss_exit_fraction=0.5))
    assert live.evaluate_protections({SYMBOL: 2780})[0].value == 1
    positions = {KEY: dict(LEG, amount=1)}
    live.synchronize_positions(positions)
    assert not live.evaluate_protections({SYMBOL: 2750})
    assert not live.protection_snapshot()["states"]
    store = Mock()
    tracker.checkpoint(live.session_snapshot(), store, 5)
    saved = store.save.call_args.args[0]
    positions["other"] = dict(LEG, ledger_id=104)
    assert tracker.prepare(live, positions) == ["other"]
    assert not live.protection_snapshot()["states"]
    restarted = recovery.ProtectionContinuity(42, 102, "live", saved)
    restarted.prior = tracker.prior
    restored = session()
    restored.restore_session_snapshot(saved)
    restarted.prepare(restored, {KEY: positions[KEY]})
    restored.synchronize_positions({KEY: positions[KEY]})
    assert not restored.evaluate_protections({SYMBOL: 2750})


def test_checkpoint_only_bypasses_interval_for_tighter_trailing_limit():
    live, tracker, _ = recover(checkpoint(trailing_stop_pct=0.05))
    store = Mock()
    for price, interval in [(3100, 0), (3200, 0), (3150, 5)]:
        assert not live.evaluate_protections({SYMBOL: price})
        tracker.checkpoint(live.session_snapshot(), store, 5)
        assert store.save.call_args.kwargs["min_interval_seconds"] == interval


def test_backtest_reversal_does_not_copy_a_long_stop_to_a_short():
    broker = MultiAssetSimulationBroker(initial_capital=10000, slippage=0, commission=0)
    portal = session().portal
    timestamp = pd.Timestamp("2026-01-01")
    entry = OrderIntent(SYMBOL, "target_quantity", 1, "entry", protection=ProtectionSpec(stop_loss_pct=0.05))
    broker.execute([entry], portal, timestamp)
    assert broker._protections[SYMBOL].side == "long"
    broker.execute([OrderIntent(SYMBOL, "target_quantity", -1, "reverse")], portal, timestamp)
    assert broker.portfolio.positions[SYMBOL].amount == -1
    assert SYMBOL not in broker._protections


def test_in_place_change_to_exit_state_forces_immediate_checkpoint():
    live, tracker, _ = recover(checkpoint())
    snapshot = live.session_snapshot()
    store = Mock()
    tracker.checkpoint(snapshot, store, 60)
    snapshot["protection"]["specs"][KEY]["take_profit_pct"] = 0.08
    tracker.checkpoint(snapshot, store, 60)
    assert store.save.call_args.kwargs["min_interval_seconds"] == 0
    tracker.checkpoint(snapshot, store, 60)
    assert store.save.call_args.kwargs["min_interval_seconds"] == 60


def test_portfolio_only_limits_do_not_raise_missing_individual_stop_warning():
    from types import SimpleNamespace

    continuity = recovery.ProtectionContinuity(1, 2, "live", {})
    continuity.unresolved = {"X": "live:99"}
    assert continuity.unresolved_count(None) == 1
    assert continuity.unresolved_count(SimpleNamespace(cfg={"stop": 0, "take": 0})) == 0
    assert continuity.unresolved_count(SimpleNamespace(cfg={"stop": 2, "take": 0})) == 1
    assert continuity.unresolved_count(SimpleNamespace(cfg={"stop": 0, "take": 3})) == 1
