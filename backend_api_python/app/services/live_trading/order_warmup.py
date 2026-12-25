"""Bounded, read-only order transport preparation outside interactive requests."""

from __future__ import annotations

import copy
import json
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from app.utils.security_fingerprint import opaque_fingerprint
from app.utils.logger import get_logger
from app.services.live_trading.public_specs import strategy_specs

logger = get_logger(__name__)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="OrderWarmup")
_MAX_PENDING = 8
_slots = threading.BoundedSemaphore(_MAX_PENDING)
_lock = threading.Lock()
_pending = set()
_completed = OrderedDict()
_warmup_cursor = 0


def prepare_dispatch_client(ctx, order_id, create_client):
    started = time.monotonic()
    client = create_client(ctx.exchange_config, market_type=ctx.market_type, user_id=ctx.strategy_user_id)
    schedule_order_warmup(ctx.exchange_config, user_id=ctx.strategy_user_id,
                          market_type=ctx.market_type, symbol=ctx.symbol)
    if ctx.exchange_id == "forthright":
        logger.info("Forthright dispatch timing pending_id=%s connect_ms=%.1f",
                    order_id, (time.monotonic() - started) * 1000)
    return client


def schedule_order_warmup(exchange_config, *, user_id, market_type, symbol, preload_specs=False) -> bool:
    """Coalesce preparation, never place orders or change leverage/margin."""
    exchange = str(exchange_config.get("exchange_id") or "").lower()
    if not preload_specs and exchange in {"binance", "bybit", "htx"}:
        return False
    if exchange not in {"binance", "okx", "bybit", "bitget", "gate", "htx", "alpaca", "ibkr"} or not symbol:
        return False
    if exchange not in {"alpaca", "ibkr"} and (
        str(symbol).lower().startswith("basket:") or market_type not in {"spot", "swap"}
        or exchange_config.get("api_family") in {"stock", "reality"}
    ):
        return False
    config = copy.deepcopy(exchange_config)
    key = opaque_fingerprint(
        str(user_id), market_type, symbol, json.dumps(config, sort_keys=True, default=str),
        namespace="order-warmup",
    )
    with _lock:
        if key in _pending or time.monotonic() < _completed.get(key, 0):
            return False
        if not _slots.acquire(blocking=False):
            return False
        _pending.add(key)

    @strategy_specs()
    def run():
        delay = 5.0
        try:
            from app.services.live_trading.factory import create_client
            from app.services.quick_trade.account_warmup import warm_quick_trade_account

            # A separate client/session avoids sharing a request's mutable Session
            # with its background preparation. Transport pools remain reusable.
            client = create_client(config, market_type="spot" if exchange == "alpaca" else market_type, user_id=user_id)
            if exchange in {"alpaca", "ibkr"}:
                client.prepare_order(symbol, market_type)
            else:
                if preload_specs and (exchange in {"binance", "gate", "bybit", "htx"}
                                      or (exchange == "bitget" and market_type == "spot")):
                    from app.services.instrument_rules import InstrumentRulesProvider

                    InstrumentRulesProvider._from_live_client(client, exchange, market_type, symbol)
                warm_quick_trade_account(
                    client, exchange_id=exchange, market_type=market_type, symbol=symbol,
                )
            delay = 30.0
        except Exception:
            logger.debug("Order warmup unavailable exchange=%s", exchange)
        finally:
            with _lock:
                _pending.discard(key)
                _completed[key] = time.monotonic() + delay
                _completed.move_to_end(key)
                while len(_completed) > 256:
                    _completed.popitem(last=False)
            _slots.release()

    try:
        _executor.submit(run)
    except Exception:
        with _lock:
            _pending.discard(key)
        _slots.release()
        return False
    return True


def schedule_alpaca_warmup(client, *, user_id, symbol):
    config = client.config
    return schedule_order_warmup({
        "exchange_id": "alpaca", "api_key": config.api_key,
        "secret_key": config.secret_key, "paper": config.paper,
        "base_url": config.base_url, "market_type": "spot",
    }, user_id=user_id, market_type="USStock", symbol=symbol)


def schedule_connected_broker_warmup(client, symbol):
    if not symbol or not _slots.acquire(blocking=False):
        return False

    def run():
        try:
            client.prepare_order(symbol)
        except Exception:
            logger.debug("Broker symbol preparation unavailable")
        finally:
            _slots.release()
    try:
        _executor.submit(run)
    except Exception:
        _slots.release()
        return False
    return True


def warm_running_strategy_accounts():
    """Prepare in the dispatcher process, before a running strategy emits orders."""
    global _warmup_cursor
    from app.services.exchange_execution import resolve_exchange_config
    from app.utils.db import get_db_connection

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT id, user_id, symbol, market_category, exchange_config
            FROM qd_strategies_trading
            WHERE status='running' AND execution_mode='live' AND id > %s
            ORDER BY id LIMIT 64""", (_warmup_cursor,))
        rows = cur.fetchall() or []
    for row in rows:
        with _lock:
            if len(_pending) >= _MAX_PENDING:
                return
        _warmup_cursor = row["id"]
        try:
            config = row.get("exchange_config") or {}
            if isinstance(config, str):
                config = json.loads(config)
            config = resolve_exchange_config(config, user_id=int(row["user_id"]))
            market = config.get("market_type") or config.get("defaultType") or "swap"
            if config.get("exchange_id") in {"alpaca", "ibkr"}:
                market = row.get("market_category") or "USStock"
            schedule_order_warmup(config, user_id=int(row["user_id"]),
                                  market_type=market, symbol=row["symbol"], preload_specs=True)
        except Exception:
            logger.debug("Running strategy preparation unavailable")
    if len(rows) < 64:
        _warmup_cursor = 0
