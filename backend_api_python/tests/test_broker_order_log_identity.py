from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import pending_order_worker as runtime
from app.services.pending_orders.error_classification import classify_strategy_exchange_log


@pytest.mark.parametrize("broker", ["alpaca", "forthright", "tiger", "webull"])
@pytest.mark.parametrize("outcome", ["submitted", "rejected", "exception", "unknown"])
def test_shared_worker_uses_actual_broker(monkeypatch, broker, outcome):
    worker = runtime.PendingOrderWorker.__new__(runtime.PendingOrderWorker)
    worker._mark_sent, worker._mark_failed, worker._mark_submit_unknown = Mock(), Mock(), Mock()
    client = Mock()
    submit = Mock(return_value=SimpleNamespace(success=outcome == "submitted", filled=0,
        avg_price=0, order_id="F1", status="submitted", raw={}, message="denied"))
    if outcome in {"exception", "unknown"}:
        submit.side_effect = ValueError("invalid quantity") if outcome == "exception" else TimeoutError("read timed out")
    monkeypatch.setattr(runtime, "submit_broker_order", submit)
    logs = Mock()
    monkeypatch.setattr(runtime, "append_strategy_log", logs)
    worker._execute_alpaca_order_locked(order_id=42, order_row={},
        payload={"signal_type": "open_long", "symbol": "00780.HK", "amount": 800, "ref_price": 8.37},
        client=client, strategy_id=7, exchange_config={"exchange_id": broker},
        market_category="HKStock", exchange_id=broker, client_order_id="stable-id",
        _notify_live_best_effort=Mock(), _console_print=Mock())
    assert submit.call_args.args[0] is client
    assert submit.call_args.kwargs["quantity"] == 800
    messages = [call.args[2] for call in logs.call_args_list]
    assert any(broker in message for message in messages)
    if broker != "alpaca":
        assert all("alpaca" not in message.lower() for message in messages)
    if outcome == "submitted":
        assert worker._mark_sent.call_args.kwargs["exchange_id"] == broker
        assert classify_strategy_exchange_log(messages[-1]) is None
    elif outcome == "unknown":
        worker._mark_submit_unknown.assert_called_once()
        worker._mark_failed.assert_not_called()
    else:
        assert worker._mark_failed.call_args.kwargs["error"].startswith(broker + "_")
        assert classify_strategy_exchange_log(messages[-1])["exchange"] == broker


@pytest.mark.parametrize("broker", ["Alpaca", "IBKR", "Forthright", "Tiger", "Webull"])
def test_submitted_and_successful_logs_are_not_failures(broker):
    for suffix in ["submitted: open_long 00780.HK status=submitted, awaiting fill", "sent: id=1", "retry 1: rate_limit"]:
        assert classify_strategy_exchange_log(f"{broker} order {suffix}") is None


def test_board_lot_failure_is_size_not_credentials():
    result = classify_strategy_exchange_log("forthright order exception (00941.HK open_long): brokerAccounts.forthright.belowBoardLot")
    assert result["exchange"] == "forthright"
    assert result["category"] == "order_size"


@pytest.mark.parametrize("reason", ["secondAuthRequired", "unlockRequired", "ipForbidden"])
def test_forthright_authorization_log_identifies_credential_failure(reason):
    result = classify_strategy_exchange_log(
        f"forthright order exception (ROST close_long): brokerAccounts.forthright.{reason}"
    )
    assert result["exchange"] == "forthright"
    assert result["category"] == "credentials"
    assert result["retryable"] is False


def test_forthright_client_service_failure_is_not_a_broker_order_rejection():
    result = classify_strategy_exchange_log(
        "Exchange client creation failed (forthright): brokerAccounts.forthright.serviceUnavailable"
    )
    assert result["exchange"] == "forthright"
    assert result["category"] == "transport"
