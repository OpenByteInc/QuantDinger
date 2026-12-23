"""Diagnostics must not affect order outcomes, expose identities or change quote handling."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.observability import market, trading


def test_order_timing_splits_queue_retries_and_nested_submit(monkeypatch):
    clock = iter((0, 1, 3, 4, 7, 9))
    emit = Mock()
    monkeypatch.setattr(trading, "perf_counter", lambda: next(clock))
    monkeypatch.setattr(trading, "_age", lambda stamp: 11)
    monkeypatch.setattr(trading, "_emit", emit)

    @trading.timed_submission
    def inner():
        return "accepted"

    @trading.timed_submission
    def submit():
        return inner()

    @trading.order_path("strategy")
    def dispatch(order_row):
        submit()
        return submit()

    assert dispatch(order_row={"id": 7}) == "accepted"
    emit.assert_called_once_with("strategy", 7, dict(queue=2, prepare=1, submit=5, between=1, post=2, total=9))
    assert inner() == "accepted"
    assert trading._active.get() is None


def test_metrics_failure_keeps_original_order_exception_and_projection_safe(monkeypatch):
    monkeypatch.setattr(trading.ORDER_SECONDS, "labels", Mock(side_effect=RuntimeError("metrics unavailable")))
    error = TimeoutError("submit timed out")

    @trading.order_path("quick_close")
    @trading.timed_submission
    def fail():
        raise error

    with pytest.raises(TimeoutError) as caught:
        fail()
    assert caught.value is error
    assert trading._active.get() is None
    trading.observe_projection({"id": 8, "received_at": "invalid"}, trading.perf_counter())


def test_execution_queue_excludes_processing_time(monkeypatch):
    emit = Mock()
    monkeypatch.setattr(trading, "_emit", emit)
    monkeypatch.setattr(trading, "_age", lambda stamp: 6)
    monkeypatch.setattr(trading, "perf_counter", lambda: 14)
    trading.observe_projection({"id": 10}, 11)
    emit.assert_called_once_with("execution_event", 10, {"queue": 3, "total": 3})


@pytest.mark.parametrize("exc, expected", [
    (TimeoutError(), "timeout"),
    (ValueError("factor.fundamentalDataUnavailable"), "empty"),
    (RuntimeError("429 Too Many Requests"), "rate_limited"),
    (RuntimeError("okx rate limit: cooldown; retry after 1s"), "cooldown"),
    (RuntimeError("marketData.rate_limited"), "rate_limited"),
    (RuntimeError("403 forbidden"), "access_denied"),
    (RuntimeError("HTTP 502"), "error"),
    (RuntimeError("bad record 14291"), "error"),
])
def test_outcomes_keep_original_exception(monkeypatch, exc, expected):
    record = Mock()
    monkeypatch.setattr(market, "report", record)
    with pytest.raises(type(exc)) as caught:
        market.market_read("okx", "ticker", Mock(side_effect=exc))
    assert caught.value is exc
    assert record.call_count == 1
    assert record.call_args.args[:3] == ("okx", "ticker", expected)


def test_worker_diagnostics_are_throttled_by_source_and_reason(monkeypatch):
    log = Mock()
    clock = iter([10, 20, 25, 70])
    monkeypatch.setattr(market, "monotonic", lambda: next(clock))
    monkeypatch.setattr(market, "_summaries", {})
    monkeypatch.setattr(market.logger, "info", log)
    for outcome in ("timeout", "timeout", "rate_limited", "timeout"):
        market.report("yahoo:chart", "chart_quote", outcome)
    assert log.call_count == 3
    assert log.call_args.args[1:] == ("yahoo", "chart_quote", "timeout", 1)


def test_structured_errors_and_bounded_provider_labels(monkeypatch):
    exc = RuntimeError()
    exc.response = SimpleNamespace(status_code=429)
    assert market.failure_reason(exc) == "rate_limited"
    exc.failure = SimpleNamespace(technical_detail="cooldown")
    assert market.failure_reason(exc) == "cooldown"
    labels = Mock()
    monkeypatch.setattr(market.READS, "labels", labels)
    batch = {"META": {"last": 5}}
    assert market.market_read("custom-1", "batch", lambda: batch, expected=2) is batch
    labels.assert_called_once_with("other", "batch", "partial")
    stale = dict(last=12, quote_source="finnhub:quote", stale=True)
    assert market.market_read("usstock", "ticker", lambda: stale) is stale
    labels.assert_called_with("finnhub", "ticker", "stale")
    market.market_read("finnhub", "quote", lambda: {"c": 0})
    labels.assert_called_with("finnhub", "quote", "empty")
