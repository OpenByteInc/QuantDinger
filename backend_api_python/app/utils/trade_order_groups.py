"""Read-only order summaries over the already enriched execution ledger."""
from decimal import Decimal, InvalidOperation


def _number(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _sum(rows, field):
    values = [_number(row.get(field)) for row in rows]
    return float(sum(values)) if all(value is not None for value in values) else None


def _key(row):
    # Grid matching has its own presentation and must keep its paired executions.
    if row.get("grid_order_id") or row.get("pnl_source") == "grid_exchange_order_pairs":
        return None
    exchange_order = str(row.get("exchange_order_id") or "").strip()
    pending_id = row.get("pending_order_id")
    identity = ("exchange", exchange_order) if exchange_order else ("pending", pending_id)
    if not identity[1]:
        return None
    return tuple(row.get(key) for key in (
        "user_id", "strategy_id", "credential_id", "exchange_id", "market_type", "symbol", "type",
    )) + identity


def group_trade_orders(rows):
    """Keep source order and never infer order identity from time, price or symbol."""
    groups = {}
    ordered = []
    for row in rows:
        key = _key(row)
        if key is None:
            ordered.append([row])
        elif key not in groups:
            groups[key] = [row]
            ordered.append(groups[key])
        else:
            groups[key].append(row)
    return [_summarize(members) if len(members) > 1 else dict(members[0]) for members in ordered]


def _summarize(rows):
    result = dict(rows[0])
    result["id"] = f"order:{result['id']}"
    result["fill_count"] = len(rows)
    result["children"] = [dict(row, is_fill_detail=True) for row in rows]
    quantities = [_number(row.get("amount")) for row in rows]
    prices = [_number(row.get("price")) for row in rows]
    valid = all(q is not None and q > 0 for q in quantities) and all(p is not None and p > 0 for p in prices)
    result["amount"] = _sum(rows, "amount")
    result["price"] = float(sum(q * p for q, p in zip(quantities, prices)) / sum(quantities)) if valid else None
    result["value"] = _sum(rows, "value")
    for field in ("profit", "profit_gross", "net_pnl", "open_commission_allocated", "close_commission",
                  "total_commission", "commission", "commission_quote", "slippage_quote"):
        result[field] = _sum(rows, field)
    currencies = {row.get("commission_ccy") for row in rows}
    if len(currencies) > 1:
        result["commission"], result["commission_ccy"] = None, "MIXED"
    if any(row.get("fee_status") not in {"actual", "actual_zero", "complete"} for row in rows):
        result.update(fee_status="pending", commission=None, commission_quote=None)
    elif any(row.get("fee_status") == "actual" for row in rows):
        result["fee_status"] = "actual"
    # A report is an order total, not an additive per-fill value.
    result["exchange_pnl"] = next(
        (row["exchange_pnl"] for row in rows if (row.get("exchange_pnl") or {}).get("status") == "reported"),
        result.get("exchange_pnl"),
    )
    references = {_number(row.get("reference_price")) for row in rows}
    result["reference_price"] = float(next(iter(references))) if len(references) == 1 and None not in references else None
    reference = result["reference_price"]
    direction = {"open_long": 1, "add_long": 1, "close_short": 1, "reduce_short": 1,
                 "open_short": -1, "add_short": -1, "close_long": -1, "reduce_long": -1}.get(result.get("type"))
    result["price_deviation_pct"] = (
        direction * (result["price"] / reference - 1) * 100
        if valid and reference and direction else None
    )
    result["exchange_fill_id"] = ""
    return result
