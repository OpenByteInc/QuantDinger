"""On-demand, scoped, read-only portfolio execution history."""
from datetime import datetime, timezone

from . import sources, storage
from .book import get_account, require


def _account(uid, scope, key):
    require(scope in ("live", "paper") and key)
    with storage.get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT config->'accounts' AS bindings, snapshot->'accounts' AS observed
                       FROM qd_asset_books WHERE user_id=%s""", (uid,))
        row = cur.fetchone()
    require(row)
    account = get_account({"accounts": storage.decode(row["bindings"]) or []}, key)
    require(account["enabled"] and account["kind"] == "api")
    observed = get_account({"accounts": storage.decode(row["observed"]) or []}, key)
    require(observed["paper"] is (scope == "paper"))
    return account, observed


def _stamp(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    try:
        t = float(value)
    except (ValueError, TypeError):
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).isoformat()
    return datetime.fromtimestamp(t / 1000 if t > 10**11 else t, timezone.utc).isoformat()


def _entry(row, product, venue):
    def field(*names):
        return next((row[k] for k in names if row.get(k) not in (None, "")), None)

    identity = field("exchange_fill_id", "execution_id", "execId", "tradeId", "fillId", "id", "trade_id")
    symbol = field("instId", "symbol", "currency_pair", "contract")
    side = str(row.get("side", "")).lower()
    side = {"bot": "buy", "sld": "sell"}.get(side, side)
    qty = sources.numeric(field("filled_qty", "filled_amount", "quantity", "fillSz", "execQty",
                                "baseVolume", "size", "qty", "amount"))
    price = sources.numeric(field("filled_avg_price", "avg_fill_price", "fillPx", "execPrice", "fillPrice", "priceAvg", "price"))
    if venue == "gate" and product == "swap" and qty:
        side = "buy" if qty > 0 else "sell"
        qty = abs(qty)
    if identity is None or not symbol or side not in ("buy", "sell") or not qty or qty < 0 or not price or price < 0:
        raise ValueError("invalid execution")
    stamp = _stamp(field("filled_at", "executed_at", "created_at", "fillTime", "ts", "createdTime", "cTime",
                         "create_time_ms", "time_ms", "create_time", "time"))
    contracts = product == "swap" and venue in ("gate", "okx")
    ccy = row.get("currency") or ("USD" if venue == "alpaca" else "")
    if venue in ("gate", "okx", "bitget", "binance", "bybit", "htx"):
        native = str(symbol).upper().removesuffix("-SWAP").split(":")[0]
        ccy = next((k for k in ("USDT", "USDC", "USD", "BTC", "ETH") if native.endswith(k)), "")
    key = (product, symbol, str(identity))
    return key, dict(symbol=symbol, side=side, quantity=qty, price=price, product=product,
                     contracts=contracts, currency=ccy, time=stamp)


def _crypto(client, venue, product):
    swap = product == "swap"
    if venue == "gate":
        endpoint = "futures/usdt" if swap else "spot"
        return client._signed_request("GET", f"/api/v4/{endpoint}/my_trades", params={"limit": 100})
    if venue == "okx":
        response = client._signed_request("GET", "/api/v5/trade/fills-history",
                                          params={"instType": "SWAP" if swap else "SPOT", "limit": "100"})
        return response["data"]
    from app.services.live_trading.bitget_classic import BitgetClassicMixClient
    from app.services.live_trading.bitget_spot_classic import BitgetClassicSpotClient
    client = client._resolve_bitget_client()
    if isinstance(client, BitgetClassicSpotClient):
        return client._signed_request("GET", "/api/v2/spot/trade/fills", params={"limit": 100})["data"]
    if isinstance(client, BitgetClassicMixClient):
        data = client._signed_request("GET", "/api/v2/mix/order/fills",
                                      params={"productType": "USDT-FUTURES", "limit": 100})["data"]
        return data["fillList"]
    data = client._signed_request("GET", "/api/v3/trade/fills",
                                  params={"category": "USDT-FUTURES" if swap else "SPOT", "limit": 100})["data"]
    return data["list"]


def recent(uid, scope, key):
    from app.services.live_trading.factory import create_client, exchange_market_scope
    account, observed = _account(uid, scope, key)
    cid, cfg, venue, paper = sources.connection_config(uid, account)
    matches = bool(paper or account.get("paper")) == (scope == "paper")
    require(matches or venue == "ibkr")
    entries, failed = {}, []
    restricted = False

    def collect(rows, product):
        if not isinstance(rows, list):
            raise ValueError("missing executions")
        for raw in rows[:100]:
            try:
                identity, item = _entry(raw, product, venue)
                entries[identity] = item
            except (ValueError, TypeError, OverflowError, AttributeError):
                failed.append(product)

    if venue in ("forthright", "alpaca", "tiger", "ibkr"):
        client = (sources.forthright_client(uid, cid, cfg, paper) if venue == "forthright"
                  else create_client(cfg, market_type="spot", user_id=uid))
        if venue == "alpaca":
            rows = client.get_fill_history(limit=100, max_pages=1)
        elif venue == "ibkr":
            summary = client.get_account_summary()
            identifier = summary.get("account") or summary.get("account_id")
            require(identifier and bool(account.get("paper") or paper or str(identifier).upper().startswith("DU"))
                    == (scope == "paper"))
            rows = client.get_executions(raise_on_error=True)
        elif getattr(client, "is_futures", False):
            return {"items": [], "status": "unsupported"}
        else:
            rows = client.get_transactions(limit=100)
        collect(rows, "broker")
    elif venue in ("gate", "okx", "bitget", "binance", "bybit", "htx"):
        markets = exchange_market_scope(cfg)
        for product in ("spot", "swap"):
            if markets not in (product, "both"):
                continue
            try:
                client = create_client(cfg, market_type=product, user_id=uid)
                if venue in ("gate", "okx", "bitget"):
                    collect(_crypto(client, venue, product), product)
                else:
                    from app.services.quick_trade.trade_history import exchange_trade_history
                    restricted = True
                    symbols = sorted({r["symbol"] for r in observed["rows"] if r["market"] == "Crypto"
                                      and bool(r.get("contract")) == (product == "swap")})
                    if not symbols or len(symbols) > 4 or observed.get("reason"):
                        failed.append(product)
                    for symbol in symbols[:4]:
                        history = exchange_trade_history(client, symbol, market_type=product, limit=100)
                        if history["supported"]:
                            collect(history["trades"], product)
                        else:
                            failed.append(product)
            except Exception:
                failed.append(product)
    else:
        return {"items": [], "status": "unsupported"}
    items, counts = [], {}
    for item in sorted(entries.values(), key=lambda e: e["time"] or "", reverse=True):
        product = item["product"]
        if counts.get(product, 0) < 100:
            items.append(item)
            counts[product] = counts.get(product, 0) + 1
    status = ("partial" if items else "failed") if failed else "ok"
    return dict(items=items, status=status, restricted=restricted)
