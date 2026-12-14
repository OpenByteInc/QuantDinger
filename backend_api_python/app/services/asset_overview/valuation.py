"""USD reference values. Account equity overrides component totals, never adds to them."""
from collections import defaultdict
import math
import threading
import time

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


def snapshot(uid, book, legacy, previous, now=None):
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
                items = [dict(r) for r in book["positions"] if r["account"] == key]
            elif cfg["kind"] == "legacy":
                items = [{k: v for k, v in r.items() if k not in ("created", "updated", "note")} for r in legacy]
            else:
                items, record["equity"], record["currency"], simulated, *margin = reads[key].result(
                    timeout=max(0, account_deadline - time.monotonic()))
                record["paper"] |= simulated
                if margin and margin[0] is not None and record["equity"] is None:
                    record["marginUSDT"] = margin[0]
                if not items and not record["equity"] and not record.get("marginUSDT") and prior.get(key, {}).get("total"):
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
                    if record["equity"] is None and "marginUSDT" not in record:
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
    quotes = sources.quotes(needed | {("USStock", "SPY"), ("Crypto", "BTC/USDT")}) if active else {}
    if fx_read:
        try:
            rates = fx_read.result(timeout=max(0, fx_deadline - time.monotonic()))
        except Exception:
            fx_read.cancel()
            rates.update(previous.get("rates", {}))
            fx_time = previous.get("fxTime", 0)
    marks = {key: q["price"] for key, q in quotes.items()}
    for acc in accounts:
        key = acc["id"]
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
                    item["markSource"] = "fixed" if acc["kind"] == "manual" else "broker"
                fx = rates.get(item["currency"])
                if not unit or unit <= 0 or not fx or (item["currency"] != "USD" and fx_time != now):
                    acc["stale"] = True
                    item.update(value=None, pnl=None)
                    continue
                size = item["quantity"] * (-1 if item.get("side") == "short" else 1)
                value = size * unit * fx
                cost = item.get("cost")
                gain = size * (unit - cost) * fx if cost and cost > 0 and item["market"] != "Cash" else None
                item.update(mark=unit, value=value, pnl=gain)
                subtotal += value
            if acc["equity"] is not None:
                fx = rates.get(acc["currency"])
                if not fx or (acc["currency"] != "USD" and fx_time != now):
                    acc["stale"] = True
                else:
                    acc["total"] = acc["equity"] * fx
                    acc["residual"] = acc["total"] - subtotal
            elif "marginUSDT" in acc:
                if not rates.get("USDT") or fx_time != now:
                    acc["stale"] = True
                else:
                    acc["marginUSD"] = acc["marginUSDT"] * rates["USDT"]
                    acc["total"] = subtotal + acc["marginUSD"]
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
