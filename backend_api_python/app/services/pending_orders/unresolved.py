"""Retire only unacknowledged submissions after a final negative order lookup."""

from datetime import datetime, timedelta, timezone
import re

from app.utils.db import get_db_connection
from app.utils.logger import get_logger


class ClientOrderMissing(Exception):
    """A client-ID order read found no matching order."""


def lookup_overdue(row):
    sent = row.get("sent_at") or row.get("processed_at") or row.get("created_at")
    if not isinstance(sent, datetime):
        return False
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - sent > timedelta(hours=24)


def missing_order_message(message):
    text = str(message).strip().lower()
    if any(word in text for word in ("timeout", "timed out", "rate limit", "unauthorized", "signature", "permission")):
        return False
    return text == "brokeraccounts.orderunavailable" or bool(re.search(
        r"\border(?:[_ -]not[_ -](?:found|exist)| does not exist| doesn't exist)\b", text
    ))


def read_broker_order(client, native_id, client_id):
    if native_id:
        return client.get_order_status(native_id)
    try:
        result = client.get_order_status_by_client_id(client_id)
    except RuntimeError as exc:
        if missing_order_message(exc):
            raise ClientOrderMissing("brokerAccounts.orderUnavailable") from exc
        raise
    if not getattr(result, "order_id", "") and not getattr(result, "filled", 0) and (
        (getattr(result, "raw", None) or {}).get("client_lookup_empty")
        or (not getattr(result, "success", True) and missing_order_message(getattr(result, "message", "")))
    ):
        raise ClientOrderMissing("brokerAccounts.orderUnavailable")
    return result


def verify_order_detail(detail, row, key):
    from app.services.live_trading.symbols import to_binance_futures_symbol
    from app.services.pending_orders.live_order_support import signal_to_side_pos_reduce

    for field in ("clientOrderId", "orderLinkId", "clOrdId", "clientOid", "client_order_id", "client-order-id", "text"):
        if detail.get(field) and str(detail[field]) != key:
            raise ValueError("client_lookup_identity_mismatch")
    symbol = next((detail[k] for k in ("symbol", "instId", "contract_code", "contract", "currency_pair")
                   if detail.get(k)), None)
    if symbol:
        pair = str(symbol).upper().removesuffix("-SWAP").replace("-", "").replace("_", "").replace("/", "")
        if pair != to_binance_futures_symbol(row["symbol"]):
            raise ValueError("client_lookup_instrument_mismatch")
    side = str(detail.get("side") or detail.get("direction") or "").lower()
    expected = str(row.get("side") or "").lower()
    if row.get("signal_type"):
        expected = signal_to_side_pos_reduce(row["signal_type"])[0]
    if side in {"buy", "sell"} and expected and side != expected:
        raise ValueError("client_lookup_side_mismatch")


def lookup_exchange_id(client, row, config):
    """Recover the actual venue ID, never submit or cancel by a guessed ID."""
    from app.services.grid.exchange_orders import _fetch_grid_client_order, _extract_order_id_from_payload, wire_client_order_id
    from app.services.live_trading.base import LiveTradingError
    from app.services.live_trading.gate import GateStockClient
    from app.services.live_trading.htx import HtxClient

    market = str(row.get("market_type") or "swap").lower()
    key = str(row.get("client_order_id") or "").strip()
    if not key or not hasattr(client, "get_order") or isinstance(client, GateStockClient):
        raise ValueError("client_lookup_unsupported")
    key = wire_client_order_id(client, market, key)
    if not key:
        raise ValueError("client_lookup_missing_key")
    try:
        data = _fetch_grid_client_order(
            client, symbol=row["symbol"], market_type=market, exchange_order_id="",
            client_order_id=key, exchange_config=config,
        )
    except LiveTradingError as exc:
        if missing_order_message(exc):
            raise ClientOrderMissing() from exc
        raise
    if data == {}:
        raise ClientOrderMissing()
    raw = data.get("raw") or data
    detail = raw.get("data", raw) if isinstance(raw, dict) else data
    if (detail == [] or detail == {}) and str(raw.get("code", "0")) in {"0", "00000", "200"}:
        raise ClientOrderMissing()
    if isinstance(detail, dict):
        verify_order_detail(detail, row, key)
    native = _extract_order_id_from_payload(data)
    if isinstance(client, HtxClient) and data.get("order_id_str"):
        native = str(data["order_id_str"])
    if not native or native == "0":
        raise ValueError("client_lookup_invalid_response")
    return native


def settle_missing_live_read(row):
    """Retry an ordinary negative read without an error log or a new order."""
    if row.get("dispatch_note") != "live_fill_sync:claim:sent":
        return False
    if expire_missing_submission(row):
        return True
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """UPDATE pending_orders SET status='sent', dispatch_note='client_lookup_pending', updated_at=NOW()
               WHERE id=%s AND status='syncing' AND updated_at=%s AND dispatch_note=%s
                 AND client_order_id=%s AND COALESCE(exchange_order_id,'')=''""",
            (row["id"], row["updated_at"], row["dispatch_note"], row["client_order_id"]),
        )
        db.commit()
        cur.close()
    return True


LOOKUP_DUE = """(
    COALESCE(dispatch_note,'') <> 'client_lookup_pending' OR COALESCE(exchange_order_id,'') <> ''
    OR updated_at < NOW() - CASE
        WHEN COALESCE(sent_at,processed_at,created_at) < NOW() - INTERVAL '1 hour' THEN INTERVAL '120 seconds'
        WHEN COALESCE(sent_at,processed_at,created_at) < NOW() - INTERVAL '15 minutes' THEN INTERVAL '30 seconds'
        ELSE INTERVAL '5 seconds' END
)"""


def expire_missing_submission(row):
    """Use the original claim as a fence. Never infer a cancellation or a fill."""
    if (row.get("dispatch_note") not in {"broker_fill_sync:sent", "live_fill_sync:claim:sent"}
            or row.get("exchange_order_id") or not row.get("client_order_id")
            or not lookup_overdue(row)):
        return False
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            UPDATE pending_orders po SET status='expired', dispatch_note='client_lookup_expired',
                updated_at=NOW()
            WHERE id=%s AND status='syncing' AND updated_at=%s AND dispatch_note=%s
              AND execution_mode='live' AND exchange_id=%s AND client_order_id=%s
              AND COALESCE(exchange_order_id,'')='' AND COALESCE(filled,0)=0
              AND COALESCE(avg_price,0)=0 AND executed_at IS NULL
              AND COALESCE(sent_at,processed_at,created_at) < NOW() - INTERVAL '24 hours'
              AND NOT EXISTS (SELECT 1 FROM qd_strategy_trades t WHERE t.pending_order_id=po.id)
              AND NOT EXISTS (SELECT 1 FROM strategy_order_intents i WHERE i.id=po.order_intent_id
                  AND (COALESCE(i.exchange_order_id,'')<>'' OR i.status IN ('filled','partially_filled')))
            RETURNING id
            """,
            (row["id"], row["updated_at"], row["dispatch_note"], row["exchange_id"], row["client_order_id"]),
        )
        expired = bool(cur.fetchone())
        if expired:
            cur.execute(
                """UPDATE strategy_order_intents i SET status='expired', updated_at=NOW()
                   FROM pending_orders po WHERE po.id=%s AND i.id=po.order_intent_id
                     AND i.strategy_id=po.strategy_id AND i.strategy_run_id=po.strategy_run_id
                     AND i.status IN ('intent_created','queued','pending','submitted','sent','cancel_requested')
                     AND COALESCE(i.exchange_order_id,'')=''""",
                (row["id"],),
            )
        db.commit()
        cur.close()
    if expired:
        get_logger(__name__).info("Client order lookup expired pending_id=%s exchange=%s", row["id"], row["exchange_id"])
    return expired
