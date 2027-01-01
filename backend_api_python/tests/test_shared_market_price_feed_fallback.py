import contextvars
import os
import threading
import time
import unittest
from unittest.mock import patch

from app.services import shared_market_price_feed as smpf
from app.services.shared_market_price_feed import _FallbackState


class TestFallbackStateNonBlocking(unittest.TestCase):

    def test_slow_loader_does_not_block_caller_past_timeout_and_reaps_later(self):
        state = _FallbackState()
        release = threading.Event()
        calls = 0

        def slow_loader():
            nonlocal calls
            calls += 1
            release.wait(timeout=2.0)
            return {"BTC/USDT": 100000.0}

        with patch.dict(
            os.environ,
            {"QD_REST_FALLBACK_TIMEOUT_SEC": "0.15", "QD_REST_FALLBACK_RETRY_SEC": "1.0"},
        ):
            t0 = time.monotonic()
            first = state.load_fallback(slow_loader, ttl_seconds=5.0)
            elapsed_first = time.monotonic() - t0
            self.assertLess(elapsed_first, 0.5)
            self.assertEqual(first.prices, {})

            # Second call while in-flight returns immediately without queueing a duplicate loader
            t1 = time.monotonic()
            second = state.load_fallback(slow_loader, ttl_seconds=5.0)
            elapsed_second = time.monotonic() - t1
            self.assertLess(elapsed_second, 0.08)
            self.assertEqual(second.prices, {})
            self.assertEqual(calls, 1)

            # Release the slow loader and verify a subsequent call reaps the completed result
            release.set()
            deadline = time.monotonic() + 1.0
            reaped = state.load_fallback(slow_loader, ttl_seconds=5.0)
            while not reaped.prices and time.monotonic() < deadline:
                time.sleep(0.02)
                reaped = state.load_fallback(slow_loader, ttl_seconds=5.0)

            self.assertEqual(reaped.prices, {"BTC/USDT": 100000.0})
            self.assertEqual(calls, 1)
            self.assertEqual(state._cooldown_until, 0.0)

    def test_contextvars_propagate_to_background_loader(self):
        owner_var = contextvars.ContextVar("market_owner", default="unset")
        observed = []

        def loader():
            observed.append(owner_var.get())
            return {"ETH/USDT": 3500.0}

        state = _FallbackState()
        token = owner_var.set("strategy-42")
        try:
            res = state.load_fallback(loader, ttl_seconds=5.0)
        finally:
            owner_var.reset(token)

        self.assertEqual(observed, ["strategy-42"])
        self.assertEqual(res.prices, {"ETH/USDT": 3500.0})

    def test_loader_exception_does_not_leak_and_sets_cooldown(self):
        state = _FallbackState()
        state.fallback_prices = {"SOL/USDT": 200.0}
        state.fallback_at = time.monotonic() - 10.0
        calls = 0

        def failing_loader():
            nonlocal calls
            calls += 1
            raise RuntimeError("transient DNS error")

        with patch.dict(
            os.environ,
            {"QD_REST_FALLBACK_TIMEOUT_SEC": "0.5", "QD_REST_FALLBACK_RETRY_SEC": "2.0"},
        ):
            first = state.load_fallback(failing_loader, ttl_seconds=1.0)
            second = state.load_fallback(failing_loader, ttl_seconds=1.0)

        self.assertEqual(first.prices, {"SOL/USDT": 200.0})
        self.assertEqual(second.prices, {"SOL/USDT": 200.0})
        self.assertEqual(calls, 1)

    def test_executor_shutdown_runtime_error_returns_cached_prices(self):
        class _ShutdownExecutor:
            def submit(self, *args, **kwargs):
                raise RuntimeError("cannot schedule new futures after interpreter shutdown")

        state = _FallbackState(
            fallback_prices={"BTC/USDT": 99.0},
            fallback_at=time.monotonic() - 10.0,
        )
        with patch.dict(
            os.environ,
            {"QD_REST_FALLBACK_TIMEOUT_SEC": "0.2", "QD_REST_FALLBACK_RETRY_SEC": "1.0"},
        ), patch.object(smpf, "_get_fallback_executor", return_value=_ShutdownExecutor()):
            res = state.load_fallback(lambda: {"BTC/USDT": 100.0}, ttl_seconds=1.0)

        self.assertEqual(res.prices, {"BTC/USDT": 99.0})
        self.assertIsNone(state._inflight_future)
        self.assertGreater(state._cooldown_until, 0.0)


if __name__ == "__main__":
    unittest.main()
