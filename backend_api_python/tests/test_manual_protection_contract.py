import inspect
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask
from flask_smorest import Api, Blueprint

from app.openapi.schemas.high_risk import QuickTradeOrderRequestSchema
from app.services.quick_trade.protection_policy import protection_values, validate_manual_protection
from app.services.quick_trade import orders, protection_journal


@pytest.fixture
def schema_http():
    app = Flask(__name__)
    app.config.update(API_TITLE="test", API_VERSION="1", OPENAPI_VERSION="3.0.3")
    api = Api(app)
    bp = Blueprint("contract", __name__)

    @bp.route("/order", methods=["POST"])
    @bp.arguments(QuickTradeOrderRequestSchema)
    def endpoint(body):
        return body

    api.register_blueprint(bp)
    return app.test_client()


@pytest.mark.parametrize("camel", [False, True])
def test_real_http_schema_accepts_trailing_parameters(schema_http, camel):
    body = dict(credential_id=1, symbol="BTC/USDT", side="buy", amount=100, market_type="swap")
    body.update({"trailingStopPct" if camel else "trailing_stop_pct": 0.02,
                 "trailingActivationPct" if camel else "trailing_activation_pct": 0.05})
    response = schema_http.post("/order", json=body)
    assert response.status_code == 200
    assert response.json["trailing_stop_pct"] == 0.02
    assert response.json["trailing_activation_pct"] == 0.05


@pytest.mark.parametrize("value", [-1, True, "NaN", "Infinity", 1, "bad"])
def test_invalid_trailing_rejected_at_http_boundary(schema_http, value):
    response = schema_http.post("/order", json=dict(
        credential_id=1, symbol="BTC/USDT", side="buy", amount=100, trailing_stop_pct=value,
    ))
    assert response.status_code == 422


@pytest.mark.parametrize("body", [
    {"trailing_activation_pct": 0.05},
    {"trailing_stop_pct": 0.02, "trailingStopPct": 0.03},
    {"tp_price": float("inf")},
])
def test_invalid_combination_rejected(body):
    with pytest.raises(ValueError):
        protection_values(body)


@pytest.mark.parametrize("boundary", ["protection_values", "validate_manual_protection"])
@pytest.mark.parametrize("message,expected", [
    ("internal-only traceback /srv/private/config", "quickTrade.protection.invalidParameters"),
    ("quickTrade.protection.unsupported", "quickTrade.protection.unsupported"),
    ("quickTrade.protection.invalidParameters", "quickTrade.protection.invalidParameters"),
])
def test_quick_trade_protection_errors_return_only_public_codes(monkeypatch, boundary, message, expected):
    from flask import g
    from app.routes import quick_trade
    from app.services.quick_trade import protection_policy
    monkeypatch.setattr(protection_policy, boundary, Mock(side_effect=ValueError(message)))
    monkeypatch.setattr(quick_trade, "_build_product_aware_config", lambda *a, **k: ({"exchange_id": "binance"}, {}))
    create = Mock()
    monkeypatch.setattr(quick_trade, "create_exchange_client", create)
    with Flask(__name__).test_request_context():
        g.user_id = 1
        response, status = inspect.unwrap(quick_trade.place_order)(dict(
            credential_id=1, symbol="BTC/USDT", side="buy", amount=100, market_type="swap",
        ))
    assert status == 400
    assert response.json == {"code": 0, "msg": expected}
    create.assert_not_called()


def test_schema_protection_validation_does_not_expose_internal_exception(schema_http, monkeypatch):
    monkeypatch.setattr("app.services.quick_trade.protection_policy.protection_values", Mock(
        side_effect=ValueError("internal-only traceback /srv/private/config"),
    ))
    response = schema_http.post("/order", json=dict(credential_id=1, symbol="BTC/USDT", side="buy", amount=100))
    assert response.status_code == 422
    assert "internal-only" not in response.get_data(as_text=True)
    assert "quickTrade.protection.invalidParameters" in response.get_data(as_text=True)


@pytest.mark.parametrize("exchange", ["binance", "okx", "bitget", "gate", "htx"])
def test_manual_percentage_trailing_supported(exchange):
    assert validate_manual_protection({"trailing_stop_pct": 0.02}, exchange_id=exchange, market_type="swap")["trailing_stop_pct"] == 0.02


@pytest.mark.parametrize("exchange", ["binance", "okx", "bitget", "gate", "htx"])
@pytest.mark.parametrize("activation", [1, 1.5])
def test_impossible_short_activation_rejected_before_entry(monkeypatch, exchange, activation):
    from flask import g
    from app.routes import quick_trade
    monkeypatch.setattr(quick_trade, "_build_product_aware_config", lambda *a, **k: ({"exchange_id": exchange}, {}))
    create = Mock()
    monkeypatch.setattr(quick_trade, "create_exchange_client", create)
    with Flask(__name__).test_request_context():
        g.user_id = 1
        response, status = inspect.unwrap(quick_trade.place_order)(dict(
            credential_id=1, symbol="BTC/USDT", side="sell", amount=100, market_type="swap",
            trailing_stop_pct=0.02, trailing_activation_pct=activation,
        ))
    assert status == 400
    assert response.json["msg"] == "quickTrade.protection.invalidParameters"
    create.assert_not_called()


def test_large_long_activation_remains_valid():
    values = validate_manual_protection(
        dict(side="buy", trailing_stop_pct=0.02, trailing_activation_pct=1.5),
        exchange_id="gate", market_type="swap",
    )
    assert values["trailing_activation_pct"] == 1.5


@pytest.mark.parametrize("exchange,market", [
    ("bybit", "swap"), ("binance", "spot"),
    ("alpaca", "USStock"), ("ibkr", "HKStock"), ("tiger", "HKStock"),
    ("webull", "USStock"), ("forthright", "HKStock"),
])
def test_unsupported_manual_trailing_rejected(exchange, market):
    with pytest.raises(ValueError, match="unsupported"):
        validate_manual_protection({"trailing_stop_pct": 0.02}, exchange_id=exchange, market_type=market)


@pytest.mark.parametrize("exchange", ["binance", "okx", "bitget", "bybit", "gate", "htx"])
def test_fixed_derivative_protection_remains_supported(exchange):
    assert validate_manual_protection({"sl_price": 90}, exchange_id=exchange, market_type="swap")["sl_price"] == 90


def test_binance_does_not_silently_clamp_callback():
    with pytest.raises(ValueError, match="invalidParameters"):
        validate_manual_protection({"trailing_stop_pct": 0.0001}, exchange_id="binance", market_type="swap")


def test_runtime_marker_cannot_be_reported_as_native_attached():
    status, _ = orders.quick_trade_protection_status(
        requested=True, market_type="swap", filled_qty=1, avg_price=100,
        responses=[{"managed_by": "strategy_runtime", "type": "trailing_stop"}],
    )
    assert status == "failed"


def test_partial_native_acknowledgements_survive_later_timeout(monkeypatch):
    receipt = {"algoId": "accepted-stop"}
    native = Mock(side_effect=[[receipt], TimeoutError("connection lost")])
    monkeypatch.setattr("app.services.live_trading.native_protection.place_native_protection_orders", native)
    with pytest.raises(orders.ProtectionSubmissionError) as caught:
        orders.attach_quick_trade_protection(
            object(), symbol="BTC/USDT", side="buy", filled_qty=1, avg_price=100,
            tp_price=110, sl_price=90, market_type="swap", exchange_config={},
            leverage=1, margin_mode="cross", client_order_id="entry1",
        )
    assert caught.value.responses == [receipt]
    assert native.call_count == 2
    assert native.call_args_list[0].args[1].take_profit_price == 0
    assert native.call_args_list[1].args[1].stop_loss_price == 0


def test_protection_claim_commits_before_external_submission(monkeypatch):
    cursor = Mock()
    cursor.fetchone.return_value = {"id": 1}
    db = Mock()
    db.cursor.return_value = cursor

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr(protection_journal, "get_db_connection", connection)
    assert protection_journal.claim_protection_submission(1, {"protection_status": "pending_fill"}, {"protection_status": "dispatching"})
    assert "RETURNING id" in cursor.execute.call_args.args[0]
    assert json.loads(cursor.execute.call_args.args[1][2]) == {"protection_status": "pending_fill"}
    db.commit.assert_called_once()
    cursor.fetchone.return_value = None
    assert not protection_journal.claim_protection_submission(1, {}, {})


def test_protection_save_does_not_overwrite_concurrent_fee_or_cancel_metadata(monkeypatch):
    cursor = Mock()
    db = Mock()
    db.cursor.return_value = cursor

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr(protection_journal, "get_db_connection", connection)
    protection_journal.save_protection_metadata(1, {
        "protection_status": "attached", "protected_filled_qty": 1,
        "fee_status": "pending", "exchange_status": "partially_filled",
    })
    sql, params = cursor.execute.call_args.args
    assert "COALESCE(raw_result->'_quick_trade', '{}'::jsonb) ||" in sql
    assert json.loads(params[0]) == {"protection_status": "attached", "protected_filled_qty": 1}


@pytest.mark.parametrize("status", ["failed", "dispatching", "pending_fill", "attached", "rejected_unfilled"])
def test_worker_never_replays_an_uncertain_protection_write(monkeypatch, status):
    from app.services import pending_order_worker as module
    worker = module.PendingOrderWorker.__new__(module.PendingOrderWorker)
    client = object()
    monkeypatch.setattr("app.services.quick_trade.credentials.build_exchange_config", lambda *a, **k: {"exchange_id": "binance"})
    monkeypatch.setattr("app.services.quick_trade.credentials.create_exchange_client", lambda *a, **k: client)
    rejected = status == "rejected_unfilled"
    monkeypatch.setattr(orders, "enrich_fill", lambda *a, **k: {
        "filled": 0 if rejected else 1, "avg_price": 0 if rejected else 100,
        "status": "rejected" if rejected else "filled",
    })
    attach = Mock(return_value=[{"algoId": "protected"}])
    monkeypatch.setattr(orders, "attach_quick_trade_protection", attach)
    monkeypatch.setattr(module, "quick_trade_status_quantity", lambda *a, **k: (1, False))
    monkeypatch.setattr("app.services.quick_trade.fee_reconciliation.fee_update_from_fill", lambda *a, **k: None)
    monkeypatch.setattr("app.services.live_trading.fee_quote.fee_to_quote", lambda *a, **k: 0)
    cursor = Mock()
    db = Mock()
    db.cursor.return_value = cursor

    @contextmanager
    def connection():
        yield db

    monkeypatch.setattr(module, "get_db_connection", connection)
    monkeypatch.setattr(protection_journal, "get_db_connection", connection)
    worker._sync_one_quick_trade_order(dict(
        id=1, user_id=1, credential_id=1, status="failed" if rejected else "submitted", symbol="BTC/USDT", side="buy",
        filled_amount=0 if rejected else 1, avg_fill_price=0 if rejected else 100, raw_result={"_quick_trade": {
            "trailing_stop_pct": 0.02, "trailing_activation_pct": 0.05,
            "protection_status": "pending_fill" if rejected else status,
            "protected_filled_qty": 0.4 if status == "attached" else 0,
        }},
    ))
    metadata = json.loads(cursor.execute.call_args.args[1][-2])
    if rejected:
        attach.assert_not_called()
        assert metadata["protection_status"] == "not_requested"
        sql = cursor.execute.call_args.args[0]
        assert "'failed'" in sql[sql.index("WHERE id"):]
        assert cursor.execute.call_args.args[1][0] == "failed"
    elif status in {"failed", "dispatching"}:
        attach.assert_not_called()
        assert metadata["protection_status"] == "failed"
    else:
        assert metadata["protection_status"] == "attached"
        assert metadata["protected_filled_qty"] == 1
        assert attach.call_args.kwargs["filled_qty"] == (0.6 if status == "attached" else 1)
        assert attach.call_args.kwargs["trailing_stop_pct"] == 0.02
        assert attach.call_args.kwargs["trailing_activation_pct"] == 0.05
        assert attach.call_args.kwargs["client_order_id"] == worker._protection_client_order_id(1, 1)


def test_agent_allows_trailing_fields_and_rejects_paper_protection_before_execution(monkeypatch):
    from app.routes.agent_v1 import quick_trade as agent
    assert {"trailing_stop_pct", "trailing_activation_pct"} <= agent._ORDER_FIELDS
    monkeypatch.setattr(agent, "paper_only", lambda: True)
    execute = Mock()
    monkeypatch.setattr(agent, "_place_live_order", execute)
    with Flask(__name__).test_request_context(json=dict(
        market="Crypto", symbol="BTC/USDT", side="buy", qty=1, trailing_stop_pct=0.02,
    )):
        response = inspect.unwrap(agent.place_order)()
    assert response[1] == 400
    execute.assert_not_called()


@pytest.mark.parametrize("symbol", ["Crypto:BTC/USDT", "USStock:AAPL", "HKStock:00700.HK"])
def test_runtime_trailing_still_tracks_extremes_after_restore_across_markets(symbol):
    from app.services.strategy_v2.protection import ProtectionSpec, ProtectionState, ProtectionEngine
    state = ProtectionState.open(
        symbol=symbol, side="long", entry_price=100,
        spec=ProtectionSpec(trailing_stop_pct=0.02, trailing_activation_pct=0.05),
        opened_at="2026-11-25T10:00:00",
    )
    engine = ProtectionEngine()
    assert engine.evaluate_price(state, timestamp="2026-11-25T10:01:00", price=150) is None
    restored = ProtectionState.from_metadata(state.metadata())
    assert engine.evaluate_price(restored, timestamp="2026-11-25T10:02:00", price=147.5) is None
    assert engine.evaluate_price(restored, timestamp="2026-11-25T10:03:00", price=147).reason == "trailing_stop"


@pytest.mark.parametrize("filled,expected", [(0, "pending_fill"), (0.1, "attached")])
def test_agent_live_order_retains_protection_for_deferred_fills(monkeypatch, filled, expected):
    from copy import deepcopy
    from app.routes.agent_v1 import quick_trade as agent
    from app.routes import quick_trade
    captured = {}
    monkeypatch.setattr("app.services.quick_trade.credentials.build_exchange_config", lambda *a, **k: {"exchange_id": "binance"})
    monkeypatch.setattr("app.services.quick_trade.credentials.create_exchange_client", lambda *a, **k: object())
    monkeypatch.setattr("app.services.live_trading.account_configuration.configure_derivatives_account", lambda *a, **k: None)
    monkeypatch.setattr("app.services.live_trading.execution.place_order_from_signal", lambda **k: SimpleNamespace(exchange_order_id="entry", filled=filled, avg_price=100 if filled else 0, raw={}))
    monkeypatch.setattr(orders, "enrich_fill", lambda *a, **k: {})
    def record(**kwargs):
        captured["initial"] = deepcopy(kwargs["raw_result"]["_quick_trade"])
        return 1
    monkeypatch.setattr(quick_trade, "_record_quick_trade", record)
    monkeypatch.setattr(protection_journal, "save_protection_metadata", lambda trade_id, meta: captured.update(final=deepcopy(meta)))
    attach = Mock(return_value=[{"algoId": "trail"}])
    monkeypatch.setattr("app.services.live_trading.native_protection.place_native_protection_orders", attach)
    result = agent._place_live_order(body=dict(
        credential_id=1, market="Crypto", symbol="BTC/USDT", side="buy", qty=0.1,
        market_type="swap", trailing_stop_pct=0.02, trailing_activation_pct=0.05,
    ), user_id=1)
    assert result["protection_status"] == expected
    assert captured["initial"]["protection_status"] == ("dispatching" if filled else "pending_fill")
    assert captured["final"]["trailing_stop_pct"] == 0.02
    assert captured["final"]["trailing_activation_pct"] == 0.05
    assert captured["final"]["protection_status"] == expected
    assert attach.call_count == (1 if filled else 0)
