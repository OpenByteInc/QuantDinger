"""Poll exchange for grid resting order fills (rate-limited for multi-tenant scale)."""

from __future__ import annotations

import os
import threading
import time
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from app.services.grid.exchange_orders import grid_submission_scope, query_grid_order_fill, wait_grid_market_fill
from app.services.grid.resting_orders_repo import GridRestingOrder, GridRestingOrderRepository
from app.services.grid.runner import get_runner
from app.services.exchange_execution import resolve_exchange_config
from app.services.live_trading.factory import create_client
from app.services.pending_orders.live_order_support import bind_instrument_product_contract
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


class GridFillPoller:
    """
    Background thread: poll open grid resting orders and dispatch fills.

    Designed for hundreds/thousands of concurrent grid bots:
    - Caps orders processed per loop (GRID_FILL_MAX_ORDERS_PER_CYCLE)
    - Per-order minimum interval (GRID_FILL_MIN_ORDER_INTERVAL_SEC)
    - Per-credential request budget per minute (GRID_FILL_MAX_REQ_PER_CREDENTIAL_PER_MIN)
    - Reuses one exchange client per credential within each cycle
    """

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._repo = GridRestingOrderRepository()
        self._interval = max(1.0, _env_float("GRID_FILL_POLL_SEC", 3.0))
        self._min_order_interval = max(2.0, _env_float("GRID_FILL_MIN_ORDER_INTERVAL_SEC", 5.0))
        self._stream_audit_interval = max(
            15.0,
            _env_float("EXECUTION_STREAM_REST_AUDIT_SEC", 30.0),
        )
        self._max_orders_per_cycle = max(10, _env_int("GRID_FILL_MAX_ORDERS_PER_CYCLE", 150))
        self._max_req_per_cred_per_min = max(10, _env_int("GRID_FILL_MAX_REQ_PER_CREDENTIAL_PER_MIN", 120))
        self._last_poll_by_order: Dict[int, float] = {}
        self._credential_req_ts: Dict[str, List[float]] = defaultdict(list)
        self._last_audit_by_strategy: Dict[int, Dict[str, object]] = {}
        self._lock = threading.Lock()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="grid-fill-poller", daemon=True)
        self._thread.start()
        logger.info(
            "GridFillPoller started interval=%ss min_order=%ss max/cycle=%s max_req/cred/min=%s",
            self._interval,
            self._min_order_interval,
            self._max_orders_per_cycle,
            self._max_req_per_cred_per_min,
        )

    def stop(self) -> None:
        self._stop.set()

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception as e:
                logger.warning("GridFillPoller error: %s", e)
            self._stop.wait(self._interval)

    def _credential_key(self, runner) -> str:
        ec = runner.exchange_config if isinstance(runner.exchange_config, dict) else {}
        cid = ec.get("credential_id") or ec.get("credentials_id")
        if cid is not None and str(cid).strip():
            return f"cred:{cid}"
        ex = str(ec.get("exchange_id") or "").strip().lower()
        return f"sid:{runner.strategy_id}:{ex or 'unknown'}"

    def _allow_credential_request(self, key: str) -> bool:
        now = time.time()
        with self._lock:
            window = self._credential_req_ts[key]
            window[:] = [t for t in window if now - t < 60.0]
            if len(window) >= self._max_req_per_cred_per_min:
                return False
            window.append(now)
            return True

    def _select_orders(self, open_orders: List[GridRestingOrder]) -> List[GridRestingOrder]:
        now = time.time()
        candidates: List[Tuple[int, float, GridRestingOrder]] = []
        for order in open_orders:
            sid = int(order.strategy_id)
            runner = get_runner(sid)
            if not runner:
                continue
            oid = int(order.id or 0)
            if not oid:
                continue
            last = self._last_poll_by_order.get(oid, 0.0)
            min_iv = self._min_order_interval * (0.5 if str(order.status or "") == "partial" else 1.0)
            if str(order.status or "") in {"filled", "cancelled"}:
                min_iv = max(min_iv, 60.0)
            try:
                from app.startup import get_execution_stream_supervisor

                ec = runner.exchange_config if runner and isinstance(runner.exchange_config, dict) else {}
                stream_healthy = get_execution_stream_supervisor().is_healthy(
                    exchange_id=str(ec.get("exchange_id") or ""),
                    credential_id=int(ec.get("credential_id") or ec.get("credentials_id") or 0),
                    market_type=str(getattr(getattr(runner, "engine", None), "cfg", None).market_type),
                )
            except Exception:
                stream_healthy = False
            if stream_healthy:
                min_iv = max(min_iv, self._stream_audit_interval)
            if now - last < min_iv:
                continue
            prio = 0 if str(order.status or "") == "partial" else 1
            candidates.append((prio, last, order))
        candidates.sort(key=lambda x: (x[0], x[1]))
        # Apply the per-account quota before the global cap, otherwise a
        # throttled account can occupy the entire batch without making a read.
        selected = []
        remaining = {}
        for _, _, order in candidates:
            runner = get_runner(int(order.strategy_id))
            if not runner:
                continue
            key = self._credential_key(runner)
            if key not in remaining:
                with self._lock:
                    used = sum(now - t < 60.0 for t in self._credential_req_ts.get(key, ()))
                remaining[key] = self._max_req_per_cred_per_min - used
            if remaining[key] > 0:
                selected.append(order)
                remaining[key] -= 1
                if len(selected) == self._max_orders_per_cycle:
                    break
        return selected

    def _poll_once(self) -> None:
        open_orders = self._repo.list_open()
        extra = self._repo.list_reconciliation()
        known = {order.id for order in open_orders}
        open_orders += [order for order in extra if order.id not in known]
        if not open_orders:
            return
        selected = self._select_orders(open_orders)
        if not selected:
            return

        clients: Dict[tuple, object] = {}
        for order in selected:
            sid = int(order.strategy_id)
            runner = get_runner(sid)
            if not runner:
                continue
            cred_key = self._credential_key(runner)
            if not self._allow_credential_request(cred_key):
                continue
            cfg = runner.engine.cfg
            client_key = (cred_key, sid, str(cfg.market_type), str(order.symbol))
            client = clients.get(client_key)
            if client is None:
                try:
                    ex_cfg = resolve_exchange_config(
                        runner.exchange_config if isinstance(runner.exchange_config, dict) else {},
                        user_id=int(getattr(runner, "user_id", 0) or 1),
                    )
                    ex_cfg = bind_instrument_product_contract(
                        ex_cfg,
                        runner.engine.trading_config,
                        symbol=order.symbol,
                        exchange_id=str(ex_cfg.get("exchange_id") or ""),
                        market_type=cfg.market_type,
                    )
                    client = create_client(ex_cfg, market_type=cfg.market_type)
                    clients[client_key] = client
                except Exception as e:
                    logger.debug("grid poller client sid=%s: %s", sid, e)
                    continue
            oid = int(order.id or 0)
            self._last_poll_by_order[oid] = time.time()
            try:
                self._poll_order(runner, client, order, cfg.market_type)
            except Exception:
                logger.exception("Grid polling deferred sid=%s oid=%s", sid, oid)

    def _poll_order(self, runner, client, order, market_type: str) -> str:
        from app.services.execution_streams.processor import ExecutionEventProcessor
        from app.services.pending_orders.fee_reconciliation import fee_breakdown_snapshot
        from app.services.live_trading.fill_accounting import lock_strategy_fills
        from app.utils.db import get_db_transaction
        from app.utils.db_postgres import run_after_commit
        from app.services.pending_orders.unresolved import ClientOrderMissing, lookup_exchange_id, lookup_overdue

        order_details = {}
        scope = (order.extra or {}).get("submission")
        if scope and scope != grid_submission_scope(client, runner.exchange_config, market_type, order.client_order_id):
            return "unknown"
        if order.status == "pending" and not order.exchange_order_id and order.client_order_id:
            if (scope and scope.get("credential") and scope.get("exchange") and scope.get("client_id")
                    and lookup_overdue(vars(order))):
                try:
                    recovered_id = lookup_exchange_id(
                        client, {**vars(order), "market_type": market_type}, runner.exchange_config,
                    )
                    if not self._repo.acknowledge_submission(order.id, recovered_id):
                        return "unknown"
                    order.exchange_order_id = recovered_id
                except ClientOrderMissing:
                    if self._repo.expire_missing_submission(order):
                        logger.info("Grid lookup expired sid=%s oid=%s", order.strategy_id, order.id)
                        return "expired"
                    return "unknown"
                except Exception:
                    logger.debug("Grid client lookup inconclusive oid=%s", order.id, exc_info=True)
                    return "unknown"
        filled, avg, status = query_grid_order_fill(
            client,
            symbol=order.symbol,
            market_type=market_type,
            exchange_order_id=order.exchange_order_id,
            client_order_id=order.client_order_id,
            exchange_config=runner.exchange_config,
            details=order_details,
            expected_side=order.side,
        )
        if status == "unknown" or not order.id:
            return "unknown"
        if status == "filled" and (filled <= 0 or avg <= 0):
            return "unknown"
        if order.status == "pending" and status == "open" and not (
            order.exchange_order_id or order_details.get("exchange_order_id")
        ):
            return "unknown"
        order.exchange_order_id = str(order_details.get("exchange_order_id") or order.exchange_order_id or "")
        details = {}
        fee_qty, fee_avg = filled, avg
        if filled > 0:
            fee_qty, fee_avg = wait_grid_market_fill(
                client,
                symbol=order.symbol,
                market_type=market_type,
                exchange_config=runner.exchange_config,
                exchange_order_id=order.exchange_order_id,
                client_order_id=order.client_order_id,
                max_wait_sec=0.0,
                details=details,
            )
        fees = fee_breakdown_snapshot(details)
        if fee_qty >= filled and fee_qty > 0 and fee_avg > 0:
            filled, avg = fee_qty, fee_avg
        elif fee_qty < filled:
            fees = {}
            details = {}
        event = dict(
            id=0,
            exchange_id=runner.exchange_config.get("exchange_id"),
            market_type=market_type,
            symbol=order.symbol,
            quantity=0,
            cumulative_quantity=filled,
            cumulative_average_price=avg,
            is_cumulative=True,
            fees_cumulative=True,
            price=avg,
            order_status=status,
            rejection_reason=order_details.get("rejection_reason") or "",
            _snapshot_fees=fees,
            _runner=runner,
            _client=client,
            fee_status=details.get("fee_status") or ("actual" if fees else "pending"),
            exchange_order_id=order.exchange_order_id,
            fee_source="rest",
        )
        try:
            with get_db_transaction():
                lock_strategy_fills(order.strategy_id)
                ExecutionEventProcessor()._project_grid(event, {"owner_id": order.id, "strategy_id": order.strategy_id})
                if status == "cancelled" and filled > 0:
                    run_after_commit(runner.engine.sync_held_cell_exits, avg)
        except Exception:
            logger.exception("Grid REST posting failed sid=%s oid=%s; retry required", order.strategy_id, order.id)
            return "unknown"
        return status

    def last_strategy_audit(self, strategy_id: int) -> Dict[str, object]:
        return dict(self._last_audit_by_strategy.get(int(strategy_id)) or {})

    def sync_strategy(self, strategy_id: int) -> int:
        """Poll every open order for one strategy immediately (UI refresh)."""
        sid = int(strategy_id)
        audit: Dict[str, object] = {
            "completed": False,
            "attempted": 0,
            "active": 0,
            "terminal": 0,
            "unknown": 0,
            "error": "",
        }
        self._last_audit_by_strategy[sid] = audit
        open_orders = self._repo.list_open(sid)
        unprocessed = self._repo.list_unprocessed(sid)
        merged: Dict[int, GridRestingOrder] = {}
        for order in open_orders + unprocessed:
            oid = int(order.id or 0)
            if oid > 0:
                merged[oid] = order
        open_orders = list(merged.values())
        if not open_orders:
            audit["completed"] = True
            return 0
        runner = get_runner(sid)
        if not runner:
            audit["error"] = "grid_runner_not_available"
            return 0
        cfg = runner.engine.cfg
        cred_key = self._credential_key(runner)
        try:
            from app.services.exchange_execution import resolve_exchange_config
            from app.services.live_trading.factory import create_client

            ex_cfg = resolve_exchange_config(
                runner.exchange_config if isinstance(runner.exchange_config, dict) else {},
                user_id=int(getattr(runner, "user_id", 0) or 1),
            )
            ex_cfg = bind_instrument_product_contract(
                ex_cfg,
                runner.engine.trading_config,
                symbol=runner.symbol,
                exchange_id=str(ex_cfg.get("exchange_id") or ""),
                market_type=cfg.market_type,
            )
            client = create_client(ex_cfg, market_type=cfg.market_type)
        except Exception as e:
            logger.debug("grid sync_strategy client sid=%s: %s", sid, e)
            audit["error"] = "grid_exchange_client_unavailable"
            return 0
        n = 0
        for order in open_orders:
            if not self._allow_credential_request(cred_key):
                break
            self._last_poll_by_order[int(order.id or 0)] = time.time()
            status = self._poll_order(runner, client, order, cfg.market_type)
            n += 1
            audit["attempted"] = n
            if status in {"open", "partial"}:
                audit["active"] = int(audit["active"] or 0) + 1
            elif status in {"filled", "cancelled", "rejected", "expired"}:
                audit["terminal"] = int(audit["terminal"] or 0) + 1
            else:
                audit["unknown"] = int(audit["unknown"] or 0) + 1
        audit["completed"] = n == len(open_orders)
        if not audit["completed"]:
            audit["error"] = "grid_exchange_audit_rate_limited"
        elif int(audit["unknown"] or 0) > 0:
            audit["error"] = "grid_exchange_orders_unverified"
        return n


_poller: Optional[GridFillPoller] = None


def get_grid_fill_poller() -> GridFillPoller:
    global _poller
    if _poller is None:
        _poller = GridFillPoller()
    return _poller


def sync_strategy_grid_orders(strategy_id: int) -> int:
    """
    Force one exchange poll for all open resting orders of a strategy.
    Used by the UI refresh button so status/filled qty update immediately.
    """
    poller = get_grid_fill_poller()
    return poller.sync_strategy(int(strategy_id))
