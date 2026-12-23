"""Common portfolio facts for read-only tools and explicitly requested diagnostics."""


def position_facts(row):
    fields = ("market", "symbol", "side", "quantity", "currency", "mark", "cost",
              "value", "pnl", "contract", "notional")
    return {key: row[key] for key in fields if key in row}


def stale_snapshot(stamp, now):
    return not stamp or not 0 <= now - stamp <= 900


def scope_facts(snap, paper, accounts):
    totals = snap["paper"] if paper else snap
    summary = {k: totals.get(k) for k in ("total", "cash", "exposure", "pnl", "unknown")}
    holdings = [r for a in accounts for r in a["rows"] if r["market"] != "Cash"]
    if summary["unknown"] and not any(r.get("pnl") is not None for r in holdings):
        summary["pnl"] = None
    by_market = {}
    unpriced = 0
    for item in holdings:
        amount = item.get("notional" if item.get("contract") else "value")
        if amount is None:
            unpriced += 1
            continue
        if item.get("contract") and item.get("side") == "short":
            amount = -amount
        market = item["market"]
        by_market[market] = by_market.get(market, 0) + amount
    return dict(summary, net_exposure_usd_by_market=by_market, unpriced_exposure_count=unpriced,
                account_count=len(accounts), holding_count=len(holdings),
                incomplete=bool(totals.get("missing")), alerts=totals.get("alerts", []))


def portfolio_facts(snap, paper, now):
    accounts = [a for a in snap["accounts"] if a["paper"] == paper]
    return dict(scope_facts(snap, paper, accounts), at=snap["at"], paper=paper, currency="USD",
                stale=stale_snapshot(snap["at"], now),
                positions=[position_facts(r) for a in accounts for r in a["rows"]])
