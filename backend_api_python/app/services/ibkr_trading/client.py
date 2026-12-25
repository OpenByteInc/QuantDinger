"""
Interactive Brokers Trading Client

Uses ib_insync library to connect to TWS or IB Gateway for trading.
"""

import threading
import asyncio
import time
import copy
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List

from app.utils.logger import get_logger
from app.utils.broker_order_validation import order_number
from app.utils.local_brokers import require_local_desktop_brokers_allowed
from app.services.ibkr_trading.symbols import normalize_symbol, format_display_symbol

logger = get_logger(__name__)


def _ensure_event_loop():
    """
    Ensure there is an event loop in the current thread.
    
    ib_insync requires an asyncio event loop to function.
    When called from Flask request threads, there may not be one.
    """
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("Event loop is closed")
    except RuntimeError:
        # No event loop exists in this thread, create one
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        logger.debug("Created new event loop for IBKR client")
    return loop

# Lazy import ib_insync to allow other features to work without it installed
ib_insync = None


def _ensure_ib_insync():
    """Ensure ib_insync is imported."""
    global ib_insync
    if ib_insync is None:
        try:
            import ib_insync as _ib
            ib_insync = _ib
        except ImportError:
            raise ImportError(
                "ib_insync is not installed. Run: pip install ib_insync"
            )
    return ib_insync


@dataclass
class IBKRConfig:
    """IBKR connection configuration."""
    host: str = "127.0.0.1"
    port: int = 7497  # TWS Live:7496, TWS Paper:7497 (IB defaults), Gateway Live:4001, Gateway Paper:4002
    client_id: int = 1
    readonly: bool = False
    account: str = ""  # Leave empty to auto-select first account
    timeout: float = 20.0  # Connection timeout in seconds
    owner_user_id: Optional[int] = None  # Trusted principal, never loaded from broker JSON.


@dataclass
class OrderResult:
    """Order execution result."""
    success: bool
    order_id: int = 0
    filled: float = 0.0
    avg_price: float = 0.0
    status: str = ""
    message: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


class IBKRClient:
    """
    Interactive Brokers Trading Client
    
    Usage:
        config = IBKRConfig(port=7497, owner_user_id=authenticated_user_id)
        client = IBKRClient(config)
        
        if client.connect():
            # Place order
            result = client.place_market_order("AAPL", "buy", 10, "USStock")
            
            # Get positions
            positions = client.get_positions()
            
            client.disconnect()
    """
    
    def __init__(self, config: Optional[IBKRConfig] = None):
        self.config = config or IBKRConfig()
        self._ib = None
        self._connected = False
        self._lock = threading.Lock()
        self._account = ""
        self._contracts = OrderedDict()
    
    @property
    def connected(self) -> bool:
        """Check if connected."""
        if self._ib is None:
            return False
        return self._ib.isConnected()
    
    def connect(self) -> bool:
        """
        Connect to TWS or IB Gateway.
        
        Returns:
            True if connected successfully
        """
        try:
            self.config.owner_user_id = require_local_desktop_brokers_allowed(self.config.owner_user_id)
        except PermissionError as exc:
            logger.warning("IBKR connection blocked by deployment policy: %s", exc)
            return False

        with self._lock:
            if self.connected:
                return True
            
            try:
                # Ensure event loop exists in this thread (required by ib_insync)
                _ensure_event_loop()
                
                _ensure_ib_insync()
                
                if self._ib is None:
                    self._ib = ib_insync.IB()
                
                logger.info(f"Connecting to IBKR: {self.config.host}:{self.config.port} (clientId={self.config.client_id})")
                
                self._ib.connect(
                    host=self.config.host,
                    port=self.config.port,
                    clientId=self.config.client_id,
                    readonly=self.config.readonly,
                    timeout=self.config.timeout
                )
                
                self._connected = True
                
                # Get account
                accounts = self._ib.managedAccounts()
                if accounts:
                    self._account = self.config.account or accounts[0]
                    logger.info(f"IBKR connected, account: {self._account}")
                else:
                    logger.warning("IBKR connected but no account info retrieved")
                
                return True
                
            except Exception as e:
                logger.error(f"IBKR connection failed: {e}")
                self._connected = False
                return False
    
    def disconnect(self):
        """Disconnect from IBKR."""
        with self._lock:
            if self._ib is not None:
                try:
                    self._ib.disconnect()
                except Exception as e:
                    logger.warning(f"IBKR disconnect exception: {e}")
                finally:
                    self._connected = False
                    logger.info("IBKR disconnected")
    
    def _ensure_connected(self):
        """Ensure connection is established."""
        require_local_desktop_brokers_allowed(self.config.owner_user_id)
        # Ensure event loop exists (may be called from different threads)
        _ensure_event_loop()
        if not self.connected:
            if not self.connect():
                raise ConnectionError("Cannot connect to IBKR")
    
    def _create_contract(self, symbol: str, market_type: str):
        """
        Create IB contract object.
        
        Args:
            symbol: Symbol code
            market_type: Market type (USStock)
        """
        _ensure_ib_insync()
        
        ib_symbol, exchange, currency = normalize_symbol(symbol, market_type)
        
        contract = ib_insync.Stock(
            symbol=ib_symbol,
            exchange=exchange,
            currency=currency
        )
        
        return contract
    
    def _qualify_contract(self, contract) -> bool:
        """Validate contract."""
        try:
            key = (contract.symbol, contract.secType, contract.exchange, contract.currency)
            cache = getattr(self, "_contracts", None)
            if cache is None:
                cache = self._contracts = OrderedDict()
            entry = cache.get(key)
            if entry and time.monotonic() < entry[0]:
                contract.update(**copy.deepcopy(entry[1]))
                cache.move_to_end(key)
                return True
            qualified = self._ib.qualifyContracts(contract)
            if qualified:
                cache[key] = (time.monotonic() + 3600, copy.deepcopy(contract.dict()))
                cache.move_to_end(key)
                while len(cache) > 128:
                    cache.popitem(last=False)
            return len(qualified) > 0
        except Exception as e:
            logger.warning(f"Contract qualification failed: {e}")
            return False
    
    # ==================== Order Methods ====================

    def prepare_order(self, symbol, market_type="USStock"):
        self._ensure_connected()
        return self._qualify_contract(self._create_contract(symbol, market_type))

    @staticmethod
    def _trade_fee_snapshot(trade) -> Dict[str, Any]:
        fees: Dict[str, float] = {}
        for fill in list(getattr(trade, "fills", None) or []):
            report = getattr(fill, "commissionReport", None)
            if report is None:
                continue
            currency = str(getattr(report, "currency", "") or "").strip().upper()
            try:
                amount = abs(float(getattr(report, "commission", 0) or 0))
            except Exception:
                amount = 0.0
            if currency and amount > 0:
                fees[currency] = fees.get(currency, 0.0) + amount
        if len(fees) == 1:
            currency, amount = next(iter(fees.items()))
            return {"commission": amount, "commission_ccy": currency, "fees_by_ccy": fees}
        return {
            "commission": 0.0,
            "commission_ccy": "MIXED" if fees else "",
            "fees_by_ccy": fees,
        }

    def _wait_for_order_update(self, trades, timeout=2.0):
        """Pump callbacks until acknowledgement/rejection, with a timeout cap."""
        deadline = time.monotonic() + timeout
        while any(str(getattr(t.orderStatus, "status", "")) in {"", "PendingSubmit", "ApiPending"} for t in trades):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # A timeout remains pending, never a reason to resubmit the order.
            self._ib.waitOnUpdate(timeout=remaining)

    def _trade_result(self, trade, *, message_prefix: str = "Order", include_execution_fees=True) -> OrderResult:
        order = trade.order
        order_status = trade.orderStatus
        status = str(getattr(order_status, "status", "") or "Unknown")
        rejected = status.lower() in ("cancelled", "apicancelled", "inactive")
        local_id = int(getattr(order, "orderId", 0) or 0)
        perm_id = int(getattr(order, "permId", 0) or 0)
        fee_snapshot = self._trade_fee_snapshot(trade)
        if include_execution_fees and not fee_snapshot.get("fees_by_ccy") and float(getattr(order_status, "filled", 0) or 0) > 0:
            fee_snapshot = self._execution_fee_snapshot(order)
        raw = {
            "orderId": local_id,
            "permId": perm_id,
            "status": status,
            "filled": float(getattr(order_status, "filled", 0) or 0),
            "remaining": float(getattr(order_status, "remaining", 0) or 0),
            "avgFillPrice": float(getattr(order_status, "avgFillPrice", 0) or 0),
            "orderRef": str(getattr(order, "orderRef", "") or ""),
            **fee_snapshot,
        }
        return OrderResult(
            success=not rejected,
            order_id=perm_id or local_id,
            filled=raw["filled"],
            avg_price=raw["avgFillPrice"],
            status=status,
            message=f"{message_prefix} {status}" if rejected else f"{message_prefix} submitted",
            raw=raw,
        )

    def _execution_fee_snapshot(self, order) -> Dict[str, Any]:
        method = getattr(self._ib, "reqExecutions", None)
        if not callable(method):
            return {"commission": 0.0, "commission_ccy": "", "fees_by_ccy": {}}
        local_id = str(getattr(order, "orderId", "") or "")
        perm_id = str(getattr(order, "permId", "") or "")
        try:
            fills = list(method() or [])
        except Exception:
            return {"commission": 0.0, "commission_ccy": "", "fees_by_ccy": {}}
        matched = []
        for fill in fills:
            execution = getattr(fill, "execution", None)
            candidate_ids = {
                str(getattr(execution, "orderId", "") or ""),
                str(getattr(execution, "permId", "") or ""),
            }
            if (local_id and local_id in candidate_ids) or (perm_id and perm_id in candidate_ids):
                matched.append(fill)
        return self._trade_fee_snapshot(type("ExecutionTrade", (), {"fills": matched})())
    
    def place_market_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        market_type: str = "USStock",
        client_order_id: str = "",
    ) -> OrderResult:
        """
        Place a market order.
        
        Args:
            symbol: Symbol code (e.g., AAPL, 0700.HK)
            side: Direction ("buy" or "sell")
            quantity: Number of shares
            market_type: Market type ("USStock")
            
        Returns:
            OrderResult
        """
        try:
            quantity = order_number(quantity)
            self._ensure_connected()
            _ensure_ib_insync()
            
            contract = self._create_contract(symbol, market_type)
            if not self._qualify_contract(contract):
                return OrderResult(
                    success=False,
                    message=f"Invalid contract: {symbol}"
                )
            
            order = ib_insync.MarketOrder(
                action="BUY" if side.lower() == "buy" else "SELL",
                totalQuantity=quantity,
                account=self._account
            )
            if str(client_order_id or "").strip():
                order.orderRef = str(client_order_id).strip()[:64]
            
            trade = self._ib.placeOrder(contract, order)
            
            self._wait_for_order_update([trade])
            
            return self._trade_result(trade, include_execution_fees=False)
            
        except Exception as e:
            logger.error(f"Order failed: {e}")
            return OrderResult(
                success=False,
                message=str(e)
            )
    
    def place_limit_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
        market_type: str = "USStock",
        client_order_id: str = "",
    ) -> OrderResult:
        """
        Place a limit order.
        
        Args:
            symbol: Symbol code
            side: Direction ("buy" or "sell")
            quantity: Number of shares
            price: Limit price
            market_type: Market type
            
        Returns:
            OrderResult
        """
        try:
            quantity = order_number(quantity)
            price = order_number(price)
            self._ensure_connected()
            _ensure_ib_insync()
            
            contract = self._create_contract(symbol, market_type)
            if not self._qualify_contract(contract):
                return OrderResult(
                    success=False,
                    message=f"Invalid contract: {symbol}"
                )
            
            order = ib_insync.LimitOrder(
                action="BUY" if side.lower() == "buy" else "SELL",
                totalQuantity=quantity,
                lmtPrice=price,
                account=self._account
            )
            if str(client_order_id or "").strip():
                order.orderRef = str(client_order_id).strip()[:64]
            
            trade = self._ib.placeOrder(contract, order)
            self._wait_for_order_update([trade])
            
            result = self._trade_result(trade, message_prefix="Limit order", include_execution_fees=False)
            result.raw["limitPrice"] = float(price)
            return result
            
        except Exception as e:
            logger.error(f"Limit order failed: {e}")
            return OrderResult(
                success=False,
                message=str(e)
            )

    def place_bracket_order(
        self,
        symbol: str,
        side: str,
        quantity: float,
        *,
        take_profit_price: float = 0.0,
        stop_loss_price: float = 0.0,
        trailing_stop_pct: float = 0.0,
        limit_price: float = 0.0,
        market_type: str = "USStock",
        client_order_id: str = "",
    ) -> OrderResult:
        """Submit a bracket and report child acknowledgements separately from entry."""
        try:
            quantity = order_number(quantity)
            limit_price = order_number(limit_price, allow_zero=True)
            take_profit_price = order_number(take_profit_price, allow_zero=True)
            stop_loss_price = order_number(stop_loss_price, allow_zero=True)
            from app.services.quick_trade.protection_policy import validate_manual_protection
            protection = validate_manual_protection({
                "tp_price": take_profit_price, "sl_price": stop_loss_price,
                "trailing_stop_pct": trailing_stop_pct,
                "order_type": "limit" if limit_price else "market",
            }, exchange_id="ibkr", market_type=market_type)
            trailing_stop_pct = protection["trailing_stop_pct"]
            self._ensure_connected()
            _ensure_ib_insync()
            contract = self._create_contract(symbol, market_type)
            if not self._qualify_contract(contract):
                return OrderResult(success=False, message=f"Invalid contract: {symbol}")

            take_profit_price = float(take_profit_price or 0.0)
            stop_loss_price = float(stop_loss_price or 0.0)
            if take_profit_price <= 0 and stop_loss_price <= 0 and trailing_stop_pct <= 0:
                return OrderResult(success=False, message="Bracket order requires a protection price")

            action = "BUY" if side.lower() == "buy" else "SELL"
            exit_action = "SELL" if action == "BUY" else "BUY"
            parent = (
                ib_insync.LimitOrder(action, quantity, float(limit_price), account=self._account)
                if float(limit_price or 0.0) > 0
                else ib_insync.MarketOrder(action, quantity, account=self._account)
            )
            if str(client_order_id or "").strip():
                parent.orderRef = str(client_order_id).strip()[:64]
            parent.orderId = self._ib.client.getReqId()
            parent.transmit = False

            children = []
            if take_profit_price > 0:
                child = ib_insync.LimitOrder(
                    exit_action,
                    quantity,
                    take_profit_price,
                    account=self._account,
                    parentId=parent.orderId,
                    tif="GTC",
                    transmit=False,
                )
                children.append(child)
            if stop_loss_price > 0:
                child = ib_insync.StopOrder(
                    exit_action,
                    quantity,
                    stop_loss_price,
                    account=self._account,
                    parentId=parent.orderId,
                    tif="GTC",
                    transmit=False,
                )
                children.append(child)
            if trailing_stop_pct > 0:
                children.append(ib_insync.Order(
                    action=exit_action, totalQuantity=quantity, orderType="TRAIL",
                    trailingPercent=float(trailing_stop_pct) * 100,
                    account=self._account, parentId=parent.orderId, tif="GTC", transmit=False,
                ))
            children[-1].transmit = True

            trade = self._ib.placeOrder(contract, parent)
            child_trades = []
            submission_uncertain = False
            try:
                for child in children:
                    child_trades.append(self._ib.placeOrder(contract, child))
                    self._ib.sleep(0.05)
                self._wait_for_order_update([trade, *child_trades])
            except Exception:
                submission_uncertain = True
                logger.warning("IBKR bracket child submission requires reconciliation", exc_info=True)
            result = self._trade_result(trade, message_prefix="Bracket order", include_execution_fees=False)
            result.raw["childOrderIds"] = [int(getattr(child, "orderId", 0) or 0) for child in children]
            child_statuses = [str(getattr(getattr(item, "orderStatus", None), "status", "") or "Unknown") for item in child_trades]
            result.raw["childOrderStatuses"] = child_statuses
            confirmed = not submission_uncertain and len(child_statuses) == len(children) and all(
                status.lower() in {"presubmitted", "submitted", "filled"} for status in child_statuses
            )
            rejected = any(status.lower() in {"cancelled", "apicancelled", "inactive"} for status in child_statuses)
            result.raw["protection_status"] = "attached" if confirmed else "failed" if rejected else "dispatching"
            result.raw["protection_error"] = "" if confirmed else "quickTrade.protection.reviewRequired"
            result.raw["takeProfitPrice"] = take_profit_price
            result.raw["stopLossPrice"] = stop_loss_price
            result.raw["trailingStopPct"] = trailing_stop_pct
            return result
        except Exception as e:
            logger.error(f"Bracket order failed: {e}")
            return OrderResult(success=False, message=str(e))
    
    def cancel_order(self, order_id: int) -> bool:
        """
        Cancel an order.
        
        Args:
            order_id: Order ID
            
        Returns:
            True if cancelled successfully
        """
        try:
            self._ensure_connected()
            
            request_all = getattr(self._ib, "reqAllOpenOrders", None)
            trades = list(request_all() or []) if callable(request_all) else list(self._ib.openTrades() or [])
            requested = str(order_id or "").strip()
            for trade in trades:
                candidate_ids = {
                    str(getattr(trade.order, "orderId", "") or ""),
                    str(getattr(trade.order, "permId", "") or ""),
                }
                if requested in candidate_ids:
                    self._ib.cancelOrder(trade.order)
                    logger.info(f"Order {order_id} cancelled")
                    return True
            
            logger.warning(f"Order not found: {order_id}")
            return False
            
        except Exception as e:
            logger.error(f"Cancel order failed: {e}")
            return False

    def get_order_status(self, order_id: int) -> OrderResult:
        """Return the latest known status for an open or completed order."""
        try:
            self._ensure_connected()
            requested = str(order_id or "").strip()
            if not requested:
                return OrderResult(success=False, message="Missing order_id")

            trades = []
            for method_name, args in (
                ("reqAllOpenOrders", ()),
                ("openTrades", ()),
                ("trades", ()),
                ("reqCompletedOrders", (False,)),
            ):
                method = getattr(self._ib, method_name, None)
                if not callable(method):
                    continue
                try:
                    trades.extend(list(method(*args) or []))
                except Exception:
                    continue

            for trade in trades:
                order = getattr(trade, "order", None)
                candidate_ids = {
                    str(getattr(order, "orderId", "") or ""),
                    str(getattr(order, "permId", "") or ""),
                }
                if requested not in candidate_ids:
                    continue
                return self._trade_result(trade)
            return OrderResult(
                success=True,
                order_id=order_id,
                status="Unknown",
                message="Order not found in the current IBKR session",
            )
        except Exception as e:
            logger.error(f"Get order status failed: {e}")
            return OrderResult(success=False, order_id=order_id, message=str(e))

    def get_order_status_by_client_id(self, client_order_id: str) -> OrderResult:
        """Return the latest order carrying the deterministic IBKR orderRef."""
        try:
            self._ensure_connected()
            requested = str(client_order_id or "").strip()
            if not requested:
                return OrderResult(success=False, message="Missing client_order_id")
            trades = []
            completed_reads = set()
            for method_name, args in (
                ("reqAllOpenOrders", ()),
                ("openTrades", ()),
                ("trades", ()),
                ("reqCompletedOrders", (False,)),
            ):
                method = getattr(self._ib, method_name, None)
                if not callable(method):
                    continue
                try:
                    trades.extend(list(method(*args) or []))
                    completed_reads.add(method_name)
                except Exception:
                    continue
            for trade in trades:
                order = getattr(trade, "order", None)
                if str(getattr(order, "orderRef", "") or "") == requested:
                    return self._trade_result(trade)
            return OrderResult(
                success=True,
                status="Unknown",
                message="Order not found by orderRef in the current IBKR session",
                raw={"orderRef": requested, "client_lookup_empty":
                     {"reqAllOpenOrders", "reqCompletedOrders"}.issubset(completed_reads)},
            )
        except Exception as e:
            logger.error(f"Get order status by orderRef failed: {e}")
            return OrderResult(
                success=False,
                message=str(e),
                raw={"orderRef": str(client_order_id or "")},
            )

    # ==================== Query Methods ====================
    
    def get_account_summary(self) -> Dict[str, Any]:
        """
        Get account summary.
        
        Returns:
            Account info dictionary
        """
        try:
            self._ensure_connected()
            
            summary = self._ib.accountSummary(self._account)
            result = {}
            for item in summary:
                result[item.tag] = {
                    "value": item.value,
                    "currency": item.currency
                }
            
            return {
                "account": self._account,
                "summary": result,
                "success": True
            }
            
        except Exception as e:
            logger.error(f"Get account summary failed: {e}")
            return {"success": False, "error": "brokerAccounts.snapshotConnectionFailed"}
    
    def get_positions(self, *, raise_on_error: bool = False) -> List[Dict[str, Any]]:
        """
        Get current positions.
        
        Returns:
            List of positions
        """
        try:
            self._ensure_connected()
            
            positions = self._ib.positions(self._account)
            result = []
            
            for pos in positions:
                contract = pos.contract
                exchange = contract.exchange or contract.primaryExchange or "SMART"
                
                result.append({
                    "symbol": format_display_symbol(contract.symbol, exchange),
                    "ib_symbol": contract.symbol,
                    "secType": contract.secType,
                    "exchange": exchange,
                    "currency": contract.currency,
                    "quantity": float(pos.position),
                    "avgCost": float(pos.avgCost),
                    "marketValue": float(pos.position) * float(pos.avgCost),
                })
            
            return result
            
        except Exception as e:
            logger.error(f"Get positions failed: {e}")
            if raise_on_error:
                raise
            return []

    def get_executions(self, symbol: str = "", *, raise_on_error: bool = False) -> List[Dict[str, Any]]:
        """Return normalized account executions for reconciliation."""
        try:
            self._ensure_connected()
            method = getattr(self._ib, "reqExecutions", None)
            if not callable(method):
                if raise_on_error:
                    raise RuntimeError("Execution history is unavailable")
                return []
            wanted = str(symbol or "").strip().upper().removeprefix("USSTOCK:")
            output: List[Dict[str, Any]] = []
            for fill in list(method() or []):
                contract = getattr(fill, "contract", None)
                execution = getattr(fill, "execution", None)
                if execution is None:
                    continue
                account = str(getattr(self, "_account", "") or "")
                if account and str(getattr(execution, "acctNumber", "") or "") != account:
                    continue
                row_symbol = str(getattr(contract, "symbol", "") or "").strip().upper()
                if wanted and row_symbol != wanted:
                    continue
                report = getattr(fill, "commissionReport", None)
                output.append({
                    "execution_id": str(getattr(execution, "execId", "") or ""),
                    "order_id": int(getattr(execution, "permId", 0) or getattr(execution, "orderId", 0) or 0),
                    "local_order_id": int(getattr(execution, "orderId", 0) or 0),
                    "client_order_id": str(getattr(execution, "orderRef", "") or ""),
                    "symbol": row_symbol,
                    "side": str(getattr(execution, "side", "") or "").upper(),
                    "quantity": float(getattr(execution, "shares", 0) or 0),
                    "price": float(getattr(execution, "price", 0) or 0),
                    "executed_at": getattr(fill, "time", None) or getattr(execution, "time", None),
                    "commission": abs(float(getattr(report, "commission", 0) or 0)) if report is not None else 0.0,
                    "commission_ccy": str(getattr(report, "currency", "") or "USD").upper(),
                })
            return output
        except Exception as e:
            logger.error(f"Get executions failed: {e}")
            if raise_on_error:
                raise
            return []
    
    def get_open_orders(self, *, raise_on_error: bool = False) -> List[Dict[str, Any]]:
        """
        Get open orders.
        
        Returns:
            List of orders
        """
        try:
            self._ensure_connected()
            
            request_all = getattr(self._ib, "reqAllOpenOrders", None)
            trades = list(request_all() or []) if callable(request_all) else list(self._ib.openTrades() or [])
            result = []
            
            for trade in trades:
                order = trade.order
                contract = trade.contract
                status = trade.orderStatus
                account = str(getattr(self, "_account", "") or "")
                if account and str(getattr(order, "account", "") or "") != account:
                    continue
                
                result.append({
                    "orderId": order.orderId,
                    "permId": getattr(order, "permId", 0),
                    "symbol": contract.symbol,
                    "action": order.action,
                    "quantity": float(order.totalQuantity),
                    "orderType": order.orderType,
                    "limitPrice": getattr(order, 'lmtPrice', None),
                    "status": status.status,
                    "filled": float(status.filled or 0),
                    "remaining": float(status.remaining or 0),
                    "avgFillPrice": float(status.avgFillPrice or 0),
                })
            
            return result
            
        except Exception as e:
            logger.error(f"Get orders failed: {e}")
            if raise_on_error:
                raise
            return []
    
    def get_quote(self, symbol: str, market_type: str = "USStock") -> Dict[str, Any]:
        """
        Get real-time quote.
        
        Args:
            symbol: Symbol code
            market_type: Market type
            
        Returns:
            Quote data
        """
        try:
            self._ensure_connected()
            
            contract = self._create_contract(symbol, market_type)
            if not self._qualify_contract(contract):
                return {"success": False, "error": f"Invalid contract: {symbol}"}
            
            # Request market data
            ticker = self._ib.reqMktData(contract, '', False, False)
            
            # Wait for data
            self._ib.sleep(2)
            
            result = {
                "success": True,
                "symbol": symbol,
                "bid": ticker.bid if ticker.bid and ticker.bid > 0 else None,
                "ask": ticker.ask if ticker.ask and ticker.ask > 0 else None,
                "last": ticker.last if ticker.last and ticker.last > 0 else None,
                "high": ticker.high if ticker.high and ticker.high > 0 else None,
                "low": ticker.low if ticker.low and ticker.low > 0 else None,
                "volume": ticker.volume if ticker.volume and ticker.volume > 0 else None,
                "close": ticker.close if ticker.close and ticker.close > 0 else None,
            }
            
            # Cancel subscription
            self._ib.cancelMktData(contract)
            
            return result
            
        except Exception as e:
            logger.error(f"Get quote failed: {e}")
            return {"success": False, "error": str(e)}
    
    def get_connection_status(self) -> Dict[str, Any]:
        """Get connection status."""
        require_local_desktop_brokers_allowed(self.config.owner_user_id)
        return {
            "connected": self.connected,
            "host": self.config.host,
            "port": self.config.port,
            "clientId": self.config.client_id,
            "account": self._account,
            "readonly": self.config.readonly,
        }


# Global singleton (optional)
_global_client: Optional[IBKRClient] = None
_global_lock = threading.Lock()


def get_ibkr_client(config: Optional[IBKRConfig] = None) -> IBKRClient:
    """
    Get global IBKR client singleton.
    
    Args:
        config: Configuration (only effective on first call)
        
    Returns:
        IBKRClient instance
    """
    global _global_client
    
    with _global_lock:
        if _global_client is None:
            _global_client = IBKRClient(config)
        return _global_client


def reset_ibkr_client():
    """Reset global client (disconnect and clear instance)."""
    global _global_client
    
    with _global_lock:
        if _global_client is not None:
            _global_client.disconnect()
            _global_client = None
