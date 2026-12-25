"""Short-lived, account-scoped broker reads. Never share snapshots across polls."""

import math
import re
import time
from collections import defaultdict

from app.services.openapi_brokers.symbols import equity_symbols_match
from app.utils.logger import get_logger

logger = get_logger(__name__)


def broker_read_reason(exc):
    """Only log internal reason keys and numeric codes, never the gateway response."""
    reason = str(exc)
    if re.fullmatch(r"brokerAccounts\.(?:forthright\.)?[A-Za-z]{1,48}|Forthright API error [0-9]{1,10}", reason):
        return reason
    return type(exc).__name__


def verify_recovered_stock_order(row, result):
    """A client ID alone must never bind the wrong position to a delayed broker reply."""
    raw = result.raw or {}
    hk = raw.get("exchange_code") == "HK"
    product = str(raw.get("product_code") or "")
    symbol = product.zfill(5) + ".HK" if hk else product
    signal = str(row.get("signal_type") or "")
    buy = signal.startswith(("open_long", "add_long", "close_short", "reduce_short"))
    sell = signal.startswith(("open_short", "add_short", "close_long", "reduce_long"))
    requested = float(row.get("amount") or 0)
    if (not str(result.order_id or "").strip() or not product or not row.get("symbol")
            or raw.get("exchange_code") not in {"HK", "US"}
            or not math.isfinite(requested) or requested <= 0 or not row.get("client_order_id")
            or not equity_symbols_match(symbol, row["symbol"], "HKStock" if hk else "USStock")
            or not (buy and raw.get("side") == "B" or sell and raw.get("side") == "S")
            or str(raw.get("external_serial_no") or "") != str(row["client_order_id"])[:64]
            or float(raw.get("order_qty") or 0) != requested):
        raise ValueError("brokerAccounts.orderIdentityMismatch")


class ForthrightFillBatch:
    def __init__(self, rows, retry_after=None):
        self.requested = defaultdict(set)
        self.snapshots = {}
        for row in rows:
            if (row.get("exchange_id") == "forthright" and row.get("status") == "sent"
                    and row.get("user_id") and row.get("credential_id") and row.get("exchange_order_id")):
                self.requested[row["user_id"], row["credential_id"]].add(str(row["exchange_order_id"]))
        # Only carry retry deadlines for unchanged groups, never previous order data.
        self.retry_after = {
            account: (ids, deadline) for account, (ids, deadline) in (retry_after or {}).items()
            if deadline > time.monotonic() and self.requested.get(account) == ids
        }

    def lookup(self, client, row, payload):
        account = (row.get("user_id"), row.get("credential_id"))
        ids = self.requested.get(account, set())
        order_id = str(row.get("exchange_order_id") or "")
        if (len(ids) < 2 or order_id not in ids or account in self.retry_after or client.is_futures
                or payload.get("strategy_cancel_requested") or not client.account_id):
            return None
        key = (*account, client.base_url, client.config.app_id, client.account_id)
        if key not in self.snapshots:
            self.snapshots[key] = {}
            try:
                self.snapshots[key] = client.today_filled_orders(ids)
            except Exception as exc:
                logger.warning("Forthright batch unavailable, using individual reads (%s)", type(exc).__name__)
            if not self.snapshots[key]:
                self.retry_after[account] = (frozenset(ids), time.monotonic() + 15.0)
        order = self.snapshots[key].get(order_id)
        if (not order or not row.get("symbol")
                or not equity_symbols_match(order["symbol"], row["symbol"], order["market"])):
            return None
        signal = row.get("signal_type")
        buy = signal in {"open_long", "add_long", "close_short", "reduce_short"}
        sell = signal in {"open_short", "add_short", "close_long", "reduce_long"}
        if not (buy and order["side"] == "buy" or sell and order["side"] == "sell"):
            return None
        if (order.get("client_order_id") and row.get("client_order_id")
                and order["client_order_id"] != row["client_order_id"]):
            return None
        try:
            quantity = float(order.get("qty") or 0)
            requested = float(row.get("amount") or 0)
        except (TypeError, ValueError):
            return None
        if (not math.isfinite(quantity) or quantity <= 0 or quantity != requested
                or order["filled_qty"] != quantity or quantity < float(row.get("filled") or 0)):
            return None
        return client._result(order)
