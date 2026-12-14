"""Read-only data sources. No user-provided URLs, trading calls or stored secrets."""
import math
import time
from concurrent.futures import ThreadPoolExecutor, wait
import requests

from .book import CURRENCIES

executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="asset_quotes")
connections = ThreadPoolExecutor(max_workers=4, thread_name_prefix="asset_accounts")


class SourceUnavailable(Exception):
    def __init__(self, paper, reason="syncFailed"):
        self.paper = paper
        self.reason = reason
        super().__init__(reason)


def numeric(value):
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError, OverflowError):
        return None


def wallet(chain, address):
    if chain == "BTC":
        reply = requests.get(f"https://blockstream.info/api/address/{address}", timeout=7, allow_redirects=False)
        reply.raise_for_status()
        stats = reply.json()["chain_stats"]
        qty = (int(stats["funded_txo_sum"]) - int(stats["spent_txo_sum"])) / 1e8
    else:
        reply = requests.post("https://ethereum-rpc.publicnode.com", timeout=7, allow_redirects=False,
                              json={"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance", "params": [address, "latest"]})
        reply.raise_for_status()
        qty = int(reply.json()["result"], 16) / 1e18
    if qty < 0:
        raise ValueError("wallet")
    return [{"symbol": chain + "/USDT", "quantity": qty, "market": "Crypto", "currency": "USDT"}] if qty else []


def rates():
    for attempt in range(2):
        try:
            reply = requests.get("https://api.coinbase.com/v2/exchange-rates?currency=USD",
                                 timeout=6, allow_redirects=False)
            reply.raise_for_status()
            quotes = reply.json()["data"]["rates"]
            return {k: 1 / float(quotes[k]) for k in CURRENCIES if (numeric(quotes.get(k)) or 0) > 0} | {"USD": 1}
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
            if attempt or (exc.response is not None and exc.response.status_code < 500):
                raise
            time.sleep(0.5)


def stock_rows(client):
    summary = client.get_account_summary()
    if not summary or summary.get("success") is False:
        raise ValueError("summary")
    values = summary.get("summary") or {}
    net = values.get("NetLiquidation") or {}
    ccy = summary.get("reporting_currency") or summary.get("currency") or net.get("currency") or "USD"
    equity = numeric(summary.get("equity", net.get("value")))
    if equity is None or ccy not in CURRENCIES:
        raise ValueError("equity")
    cash = numeric(summary.get("cash", (values.get("TotalCashValue") or {}).get("value")))
    rows = []
    for item in client.get_positions(raise_on_error=True):
        symbol = str(item["symbol"]).upper()
        amount = float(item.get("quantity", item.get("qty", item.get("position"))))
        if not amount:
            continue
        currency = item.get("currency") or ccy
        mark = numeric(item.get("mark_price") or item.get("current_price") or item.get("currentPrice") or item.get("marketPrice"))
        security = item.get("secType")
        market = item.get("market")
        if security in ("CASH", "FX") or market == "Forex":
            market = "Forex"
            base = str(item.get("ib_symbol") or symbol).upper()
            if len(base) == 3 and base.isalpha() and item.get("currency"):
                symbol = f"{base}/{currency}"
        elif security in ("FUT", "CONTFUT") or market == "Futures":
            market = "Futures"
        elif security not in (None, "STK", "ETF"):
            market = "Other"
        else:
            market = {"HKD": "HKStock", "CNY": "CNStock"}.get(currency, "USStock")
        if market in ("Futures", "Forex", "Other"):
            rows.append(dict(symbol=symbol, market=market, contract=True, currency=currency,
                             quantity=abs(amount), side="short" if amount < 0 or item.get("side") == "short" else "long",
                             price=mark, cost=numeric(item.get("avg_entry_price")),
                             reportedPnl=numeric(item.get("unrealized_pnl")) if item.get("currency") else None))
            continue
        if not mark and item.get("market_value"):
            mark = abs(float(item["market_value"]) / amount)
        rows.append(dict(symbol=symbol, quantity=abs(amount), market=market, currency=currency,
                         side="short" if amount < 0 or str(item.get("side")).lower() == "short" else "long",
                         price=mark, cost=numeric(item.get("avg_entry_price") or item.get("avgCost") or item.get("avg_cost")
                                                  or item.get("entry_price") or item.get("average_cost"))))
    if cash:
        rows.append(dict(symbol=ccy, currency=ccy, market="Cash", quantity=cash))
    return rows, equity, ccy, str(summary.get("account") or summary.get("account_id") or "")


def external(uid, account, forthright_lock):
    kind = account["kind"]
    if kind in ("ETH", "BTC"):
        return wallet(kind, account["address"]), None, None, False
    cid, cfg, venue, paper = connection_config(uid, account)
    try:
        if venue == "forthright":
            # Securities and futures share the account-list endpoint and its rate limit.
            with forthright_lock:
                return read_connection(uid, cid, cfg, venue, paper)
        return read_connection(uid, cid, cfg, venue, paper)
    except SourceUnavailable:
        raise
    except Exception as exc:
        raise SourceUnavailable(paper) from exc


def connection_config(uid, account):
    from app.services.exchange_execution import resolve_exchange_config
    from app.services.live_trading.factory import exchange_trading_environment

    cid = account["credential"]
    cfg = resolve_exchange_config({"credential_id": cid}, user_id=uid)
    venue = cfg["exchange_id"].lower()
    paper = exchange_trading_environment(cfg, venue) != "live"
    if venue == "forthright":
        from app.services.openapi_brokers.forthright import gateway_environment
        paper |= gateway_environment(cfg) != "live"
    if venue == "ibkr":
        paper |= str(cfg.get("ibkr_port") or 7497) in ("7497", "4002")
    return cid, cfg, venue, paper


def read_connection(uid, cid, cfg, venue, paper):
    from app.services.live_trading.factory import create_client, exchange_market_scope
    from app.services.live_trading.account_snapshot import fetch_crypto_holdings

    if venue == "forthright":
        client = forthright_client(uid, cid, cfg, paper)
        rows, equity, currency, _ = stock_rows(client)
        return rows, equity, currency, paper
    if venue in ("alpaca", "ibkr", "tiger", "webull"):
        rows, equity, currency, identifier = stock_rows(create_client(cfg, market_type="spot", user_id=uid))
        if venue == "ibkr":
            paper |= identifier.upper().startswith("DU")
        return rows, equity, currency, paper

    snap = fetch_crypto_holdings(cfg, venue, exchange_market_scope(cfg), uid)
    if snap.get("error") or (snap.get("partial") and not (snap.get("spot_positions") or snap.get("swap_positions"))):
        reason = "regionBlocked" if "HTTP 451" in str(snap.get("error")) else "syncFailed"
        raise SourceUnavailable(paper, reason)
    rows = []
    for leg in ("spot_positions", "swap_positions"):
        for item in snap[leg]:
            symbol = item["symbol"].upper()
            coin = symbol.split("/")[0]
            cash = leg == "spot_positions" and coin in CURRENCIES
            swap = leg == "swap_positions"
            quotes = item.get("valuation") or {}
            quote = symbol.partition("/")[2].split(":")[0]
            linear = swap and quote in ("USDT", "USDC") and quotes.get("settlement") in (None, "", quote)
            rows.append(dict(symbol=coin if cash else symbol, currency=coin if cash else quote if swap else "USDT",
                             market="Cash" if cash else "Crypto", quantity=abs(float(item["size"])),
                             side=item.get("side", "long"), cost=numeric(item.get("entry_price")),
                             contract=swap, venue=venue, incomplete=bool(snap.get("partial"))))
            if swap:
                rows[-1].update(price=numeric(quotes.get("mark")), linear=linear,
                                reportedPnl=numeric(quotes.get("upl")) if linear else None)
    equity = numeric(snap.get("equityUSD"))
    margin = numeric(snap.get("marginUSDT")) if equity is None else None
    return rows, equity, "USD" if equity is not None else None, paper, margin


def forthright_client(uid, cid, cfg, paper):
    from app.services.openapi_brokers import ForthrightClient, ForthrightConfig
    from app.services.openapi_brokers.base import BrokerApiError
    from app.services.openapi_brokers.forthright_authorization import bind_authorization_observer
    config = {k: cfg[k] for k in ForthrightConfig.__dataclass_fields__ if k in cfg}
    config["environment"] = "sandbox" if paper else "live"
    client = ForthrightClient(ForthrightConfig(**config))
    bind_authorization_observer(client, user_id=uid, credential_id=cid)
    try:
        client.connect()
    except BrokerApiError as exc:
        if str(getattr(exc, "broker_details", {}).get("code")) != "429":
            raise
        time.sleep(2)
        client.connect()
    return client


def portfolio_quote(market, symbol):
    from app.services.market_data_service import market_data
    from app.services.portfolio.pricing import get_single_price

    if market == "USStock" and not market_data.prefix(market):
        from app.data_sources import DataSourceFactory
        from app.services.market_schedule import valid_us_portfolio_mark
        quote = DataSourceFactory.get_source(market).regular_quote(symbol)
        stamp = numeric(quote.get("quote_time"))
        if quote.get("stale") or not valid_us_portfolio_mark(stamp):
            return {}
        return dict(price=quote.get("last"), source=quote["quote_source"], timestamp=stamp)
    return get_single_price(market, symbol)


def quotes(keys):
    jobs = {executor.submit(portfolio_quote, market, symbol): (market, symbol) for market, symbol in sorted(keys)}
    if not jobs:
        return {}
    ready, pending = wait(jobs, timeout=18)
    for job in pending:
        job.cancel()
    result = {}
    for job in ready:
        if not job.exception():
            quote = job.result()
            price = numeric(quote.get("price"))
            if price and price > 0:
                result[jobs[job]] = dict(price=price, source=quote.get("source"), at=quote.get("timestamp"))
    return result
