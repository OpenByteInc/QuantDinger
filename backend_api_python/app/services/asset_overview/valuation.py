"""USD reference values. Account equity overrides component totals, never adds to them."""
from app.services.market.entitlements import owned_reads
from collections import defaultdict
import math
import threading
import time

from app.services.market_data_service import market_data
from . import sources
from .book import notifications


def contract_metrics(item, fx):
    """Notional measures exposure. It is never part of the cash or equity subtotal."""
    mark = item.get("price")
    item.update(value=None, mark=mark if mark and mark > 0 else None, pnl=None, notional=None)
    if not fx:
        return
    reported = item.get("reportedPnl")
    if reported is not None:
        item["pnl"] = reported * fx
    if not item.get("linear") or not item["mark"]:
        return
    size = item["quantity"] * (-1 if item.get("side") == "short" else 1)
    item["notional"] = abs(size * mark * fx)
    if reported is None and (item.get("cost") or 0) > 0:
        item["pnl"] = size * (mark - item["cost"]) * fx


def paper_days(accounts, previous, epoch, now, flows=None):
    """Retain one observation per UTC day for comparable simulated accounts only."""
    history = previous.get("paperDays", []) if previous.get("paperEpoch", previous.get("epoch")) == epoch else []
    day = now // 86400
    history = [p for p in history if day - 370 <= p["at"] // 86400 < day]
    paper = [a for a in accounts if a["paper"]]
    covered = [a for a in paper if not a.get("stale") and not a.get("partial") and a.get("total") is not None]
    if covered:
        history.append(dict(at=now, total=sum(a["total"] for a in covered),
                            scope=sorted(a["id"] for a in covered), count=len(paper)))
        if flows:
            history[-1]["flows"] = sum(flows.get(a["id"], 0) for a in covered)
    return history


def quote_key(row):
    market, currency = row["market"], row["currency"]
    if market in ("Fund", "Other", "Cash"):
        return None
    native = {"USStock": "USD", "HKStock": "HKD", "CNStock": "CNY"}.get(market)
    if native and currency != native:
        return None
    return market, row["symbol"]


def value_spot(row, unit, fx):
    size = row["quantity"] * (-1 if row.get("side") == "short" else 1)
    cost = row.get("cost")
    gain = size * (unit - cost) * fx if cost and cost > 0 and row["market"] != "Cash" else None
    row.update(mark=unit, value=size * unit * fx, pnl=gain)


def manual_account(cfg, positions, prior, rates, quotes, now):
    """Project authoritative rows using only compatible marks, never cached quantities."""
    old = {(r["market"], r["symbol"], r["currency"]): r for r in prior.get("rows", [])
           if r.get("mark") and r.get("markSource") != "fixed" and not r.get("price")
           and r.get("markFeed", "") == market_data.prefix(r["market"])}
    rows = []
    stale = False
    for p in positions:
        row = dict(p, price=None, group=p.get("group") or cfg.get("group", ""), value=None, pnl=None)
        rows.append(row)
        key = quote_key(row)
        if row["market"] == "Cash":
            unit = 1
        else:
            if key:
                row["markFeed"] = market_data.prefix(row["market"])
            cached = old.get((row["market"], row["symbol"], row["currency"]), {}) if key else {}
            quote = (quotes or {}).get(key, {})
            if quote.get("price"):
                unit = quote["price"]
                row.update(markSource=quote.get("source"), markAt=quote.get("at"))
            else:
                unit = cached.get("mark")
                row.update(markSource=cached.get("markSource"), markAt=cached.get("markAt"))
                if unit and (quotes is not None or cached.get("cached") or
                             (prior.get("stale") and not prior.get("partial"))):
                    row["cached"] = True
                    stale = True
        fx = rates.get(row["currency"])
        if unit and fx:
            value_spot(row, unit, fx)
        elif unit:
            row["mark"] = unit
    values = [r["value"] for r in rows if r["value"] is not None]
    partial = len(values) != len(rows)
    return dict(id=cfg["id"], kind="manual", name=cfg["name"], paper=cfg.get("paper", False),
                equity=None, currency=None, rows=rows, stale=stale or partial, partial=partial,
                observed=prior.get("observed") if stale or quotes is None else (None if partial else now),
                total=sum(values) if values or not rows else None)


def project_manual(book, previous, *, quotes=None, paper=None, now=None):
    """Rebuild manual rows without reading brokers or advancing the complete snapshot clock."""
    snap = dict(previous)
    prior = {a["id"]: a for a in snap.get("accounts", [])}
    accounts = []
    positions = defaultdict(list)
    for p in book["positions"]:
        positions[p["account"]].append(p)
    rates = snap.get("rates", {"USD": 1})
    if snap.get("fxTime") != snap.get("at"):
        rates = {"USD": 1}
    for cfg in book["accounts"]:
        if not cfg["enabled"]:
            continue
        key = cfg["id"]
        if cfg["kind"] != "manual" or (paper is not None and cfg["paper"] != paper):
            if key in prior:
                accounts.append(prior[key])
            continue
        accounts.append(manual_account(cfg, positions[key], prior.get(key, {}), rates, quotes, now))
    if book.get("legacy") and "legacy" in prior:
        accounts.append(prior["legacy"])
    snap.update(accounts=accounts, **summarize(accounts, book["threshold"], False),
                paper=summarize(accounts, notifications(book, True)["threshold"], True))
    snap["epoch"] = book["epoch"]
    epoch = book.get("paperEpoch", book["epoch"])
    if snap.get("paperEpoch") != epoch:
        snap.update(paperDays=[], paperEpoch=epoch)
    return snap


def _margin_usd(balances, rates, fresh):
    total = 0.0
    for currency, amount in balances.items():
        if not amount:
            continue
        if currency != "USD" and (not fresh or not rates.get(currency)):
            return None
        total += amount * rates[currency]
    return total if math.isfinite(total) else None


@owned_reads
def snapshot(uid, book, legacy, previous, now=None, *, interactive=False):
    now = now or int(time.time())
    forthright_lock = threading.Lock()
    reads = {a["id"]: sources.connections.submit(sources.external, uid, a, forthright_lock)
             for a in book["accounts"] if a["enabled"] and a["kind"] != "manual"}
    rates = {"USD": 1}
    fx_time = now
    active = any(a["enabled"] for a in book["accounts"]) or bool(legacy and book["legacy"])
    account_deadline = time.monotonic() + 25
    fx_deadline = time.monotonic() + 15
    fx_read = sources.connections.submit(sources.rates) if active else None
    prior = {row["id"]: row for row in previous.get("accounts", [])}
    accounts, needed = [], set()
    margins = {}
    configs = list(book["accounts"])
    if legacy and book["legacy"]:
        configs.append(dict(kind="legacy", id="legacy", enabled=True, name=""))
    for cfg in configs:
        if not cfg["enabled"]:
            continue
        key = cfg["id"]
        record = dict(id=key, name=cfg["name"], kind=cfg["kind"], paper=cfg.get("paper", False),
                      observed=now, stale=False, rows=[], equity=None, currency=None)
        accounts.append(record)
        try:
            if cfg["kind"] == "manual":
                record["rows"] = [p for p in book["positions"] if p["account"] == key]
                needed.update(k for p in record["rows"] if (k := quote_key(p)))
                continue
            elif cfg["kind"] == "legacy":
                items = [{k: v for k, v in r.items() if k not in ("created", "updated", "note")} for r in legacy]
            else:
                items, record["equity"], record["currency"], simulated, *margin = reads[key].result(
                    timeout=max(0, account_deadline - time.monotonic()))
                record["paper"] |= simulated
                if margin and margin[0] and record["equity"] is None:
                    margins[key] = margin[0]
                if not items and not record["equity"] and key not in margins and prior.get(key, {}).get("total"):
                    raise ValueError("unexpected empty snapshot")
            for item in items:
                if item.pop("incomplete", False):
                    record["partial"] = True
                item["account"] = key
                item["group"] = item.get("group") or cfg.get("group", "")
                if not math.isfinite(item["quantity"]):
                    raise ValueError("invalid quantity")
                if item["market"] == "Cash":
                    item["price"] = 1
                elif item.get("contract"):
                    if record["equity"] is None and key not in margins:
                        record["partial"] = True
                        record["marginMissing"] = True
                elif (item.get("price") or 0) <= 0:
                    needed.add((item["market"], item["symbol"]))
            record["rows"] = items
        except Exception as exc:
            if key in reads:
                reads[key].cancel()
            old = prior.get(key, {})
            record["paper"] |= getattr(exc, "paper", old.get("paper", False))
            if old.get("paper") == record["paper"]:
                record.update(old)
            record["reason"] = getattr(exc, "reason", "syncFailed")
            record["name"] = cfg["name"]
            record["stale"] = True
            record["observed"] = record.get("observed") if "total" in record else None
    quotes = sources.quotes(needed, benchmark_wait=0 if interactive else 18) if active else {}
    if fx_read:
        try:
            rates = fx_read.result(timeout=max(0, fx_deadline - time.monotonic()))
        except Exception:
            fx_read.cancel()
            rates.update(previous.get("rates", {}))
            fx_time = previous.get("fxTime", 0)
    marks = {key: q["price"] for key, q in quotes.items()}
    for acc, cfg in zip(accounts, (c for c in configs if c["enabled"])):
        key = acc["id"]
        if cfg["kind"] == "manual":
            available = rates if fx_time == now else {"USD": 1}
            acc.update(manual_account(cfg, acc["rows"], prior.get(key, {}), available, quotes, now))
            continue
        if not acc["stale"]:
            subtotal = 0
            for item in acc["rows"]:
                if item.get("contract"):
                    fx = rates.get(item["currency"]) if item["currency"] == "USD" or fx_time == now else None
                    contract_metrics(item, fx)
                    continue
                quote = quotes.get((item["market"], item["symbol"]), {})
                unit = item.get("price")
                if not unit or unit <= 0:
                    unit = quote.get("price")
                    item.update(markSource=quote.get("source"), markAt=quote.get("at"))
                elif item["market"] != "Cash":
                    item["markSource"] = "broker"
                fx = rates.get(item["currency"])
                if not unit or unit <= 0 or not fx or (item["currency"] != "USD" and fx_time != now):
                    acc["stale"] = True
                    item.update(value=None, pnl=None)
                    continue
                value_spot(item, unit, fx)
                subtotal += item["value"]
            if acc["equity"] is not None:
                fx = rates.get(acc["currency"])
                if not fx or (acc["currency"] != "USD" and fx_time != now):
                    acc["stale"] = True
                else:
                    acc["total"] = acc["equity"] * fx
                    acc["residual"] = acc["total"] - subtotal
            elif key in margins:
                margin_usd = _margin_usd(margins[key], rates, fx_time == now)
                if margin_usd is None:
                    acc["stale"] = True
                else:
                    if "USDT" in margins[key]:
                        acc["marginUSDT"] = margins[key]["USDT"]
                    acc["marginUSD"] = margin_usd
                    acc["total"] = subtotal + margin_usd
            else:
                acc["total"] = None if acc["rows"] and all(r.get("contract") for r in acc["rows"]) else subtotal
            if acc["stale"]:
                if (prior.get(key, {}).get("observed") and prior[key]["paper"] == acc["paper"]
                        and previous.get("version") == book.get("_version") and previous.get("epoch") == book["epoch"]):
                    acc.update(prior[key], stale=True)
                else:
                    acc["observed"] = None
                    acc["partial"] = True
                    if not any(r.get("value") is not None for r in acc["rows"]) and acc["equity"] is None:
                        acc["total"] = None

    return dict(at=now, epoch=book["epoch"], rates=rates, fxTime=fx_time, accounts=accounts,
                paperEpoch=book.get("paperEpoch", book["epoch"]),
                paperDays=paper_days(accounts, previous, book.get("paperEpoch", book["epoch"]), now,
                                     book.get("paperFlows")),
                **summarize(accounts, book["threshold"], False),
                paper=summarize(accounts, notifications(book, True)["threshold"], True),
                SPY=marks.get(("USStock", "SPY")), BTC=(marks.get(("Crypto", "BTC/USDT")) or 0) * rates.get("USDT", 0))


def summarize(accounts, threshold, paper):
    accounts = [a for a in accounts if a["paper"] == paper]
    missing = []
    total, cash, exposure, pnl, unknown = 0, 0, 0, 0, 0
    weights = defaultdict(float)
    for acc in accounts:
        if acc.get("stale") or acc.get("partial"):
            missing.append(acc["id"])
        total += acc.get("total") or 0
        for row in acc["rows"]:
            value = row.get("value") or 0
            if row["market"] == "Cash":
                cash += value
            else:
                weights[row["market"] + ":" + row["symbol"]] += value
                exposure += abs(value) + (row.get("notional") or 0)
                if row.get("pnl") is None:
                    unknown += 1
                else:
                    pnl += row["pnl"]
    concentration = [k for k, v in weights.items() if not missing and total > 0 and abs(v) * 100 / total >= threshold]
    if missing and not any(a.get("total") is not None for a in accounts):
        total = cash = None
        if not any(r.get("notional") is not None for a in accounts for r in a["rows"]):
            exposure = None
        if not any(r.get("pnl") is not None for a in accounts for r in a["rows"]):
            pnl = None
    return dict(missing=missing, total=total, cash=cash, exposure=exposure, unknown=unknown,
                pnl=pnl, alerts=concentration)
