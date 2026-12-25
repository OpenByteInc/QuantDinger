"""Market-wide reference data, kept outside the strategy's tradable universe."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import partial
from statistics import StatisticsError, correlation, median

from app.services.ai_manager_evidence import fields
from app.services.ai_manager_sources import _OPTIONAL, _READERS, bars, gather, public, public_enabled, utc
from app.services.ai_manager_technical import cmf20, number
from app.services.strategy_v2.instruments import parse_instrument

_SECTORS = {"Technology": "XLK", "Communication Services": "XLC", "Financial Services": "XLF",
            "Consumer Cyclical": "XLY", "Healthcare": "XLV", "Energy": "XLE", "Industrials": "XLI",
            "Basic Materials": "XLB", "Consumer Defensive": "XLP", "Utilities": "XLU", "Real Estate": "XLRE"}
_BENCHMARKS = {"USStock": "^GSPC", "HKStock": "^HSI", "CNStock": "000300.SS", "Crypto": "BTC/USDT"}


def _series(pairs):
    points = {str(d)[:10]: v for d, value in pairs if (v := number(value)) is not None and v > 0}
    dates = sorted(points)
    if not dates:
        return {}
    last = points[dates[-1]]
    changes = {f"change_{n}_pct": round((last / points[dates[-1-n]] - 1)*100, 3)
               for n in (1, 5, 20) if len(dates) > n}
    return {"date": dates[-1], "value": round(last, 8), **changes}


def _benchmarks(market):
    import yfinance as yf

    names = ["^GSPC", "^IXIC", "^DJI", "^VIX", "DX-Y.NYB", "^TNX", "GC=F", "CL=F"]
    if market == "HKStock":
        names.extend(["^HSI", "^HSCE", "CNY=X"])
    elif market == "CNStock":
        names.extend(["000300.SS", "000001.SS", "CNY=X"])
    elif market == "USStock":
        names.extend(_SECTORS.values())
        names.append("SOXX")
    frame = yf.download(names, period="3mo", interval="1d", group_by="ticker",
                        auto_adjust=True, threads=4, progress=False, timeout=4)
    result = {}
    for name in names:
        if (name, "Close") in frame.columns:
            series = frame[name].dropna(subset=["Close"]).sort_index()
            points = _series(series["Close"].items())
            if points:
                if name in _SECTORS.values() or name == "SOXX":
                    rows = series.tail(20).rename(columns=str.lower).to_dict("records")
                    pressure = cmf20(rows)
                    if pressure is not None:
                        points["cmf20_proxy"] = round(pressure, 4)
                if name == _BENCHMARKS.get(market) or name in _SECTORS.values():
                    points["prior"] = _series(series["Close"].iloc[:-1].items())
                result[name] = points
    if result:
        return {"source": "yfinance", "retrieved_at": utc(), "basis": "daily_may_include_live_session",
                "series": result, "missing": [n for n in names if n not in result]}


def _hk_tech():
    import akshare as ak

    data = ak.stock_hk_index_daily_sina(symbol="HSTECH")
    values = _series(zip(data["date"], data["close"]))
    if values:
        return dict(values, source="sina", retrieved_at=utc(), basis="daily_may_include_live_session")


def _connect():
    import akshare as ak

    rows = ak.stock_hsgt_fund_flow_summary_em().to_dict("records")
    result = []
    for row in rows:
        if "南" not in str(row.get("资金方向")):
            continue
        amount = number(row.get("成交净买额"))
        if amount is not None:
            result.append({"date": str(row["交易日"]), "route": str(row["板块"]),
                           "net_buy_direction": "in" if amount > 0 else "out" if amount < 0 else "flat"})
    if result:
        return {"source": "eastmoney", "channels": result}


def _policy():
    from app.data_providers.macro_series import get_macro_series_provider

    values = get_macro_series_provider().fetch_fred_series("DFF", limit=8)
    for row in values.get("observations", []):
        if (rate := number(row.get("value"))) is not None:
            return {"effective_fed_funds_pct": rate, "as_of": row["date"], "source": "FRED:DFF"}


def _crypto_reference(asset):
    rows = bars(asset, "1d")
    result = _series(((datetime.fromtimestamp(r["time"], timezone.utc) + timedelta(days=1)).date(), r["close"])
                     for r in rows)
    if result:
        return dict(result, venue=asset.exchange_id, basis="closed_spot_daily_bar_end_utc")


def _market_reads(uid, cfg):
    from app.data_providers import sentiment

    market = cfg["market"]
    if not public_enabled(market):
        return {"status": "disabled"}
    jobs = {"indices": (_READERS, partial(public, _benchmarks, market)),
            "treasuries": (_OPTIONAL, partial(public, sentiment.fetch_yield_curve, ttl=3600)),
            "policy": (_OPTIONAL, partial(public, _policy, ttl=3600))}
    if market == "Crypto":
        venue = parse_instrument(cfg["instruments"][0]).exchange_id
        for ticker in ("BTC/USDT", "ETH/USDT"):
            reference = parse_instrument(f"Crypto:{ticker}@{venue}:spot")
            jobs[ticker] = (_READERS, partial(_crypto_reference, reference))
        jobs["crypto_fear_greed"] = (_OPTIONAL, partial(public, sentiment.fetch_fear_greed_index, ttl=1800))
    if market == "HKStock":
        jobs["HSTECH"] = (_OPTIONAL, partial(public, _hk_tech, ttl=900))
        jobs["southbound"] = (_OPTIONAL, partial(public, _connect))
    results = gather(uid, jobs, timeout=8)
    if "treasuries" in results:
        results["treasuries"] = fields(results["treasuries"], "yield_10y yield_2y spread change as_of source")
    results["unavailable"] = sorted(set(jobs) - results.keys())
    return results


def market_context(uid, cfg, state):
    try:
        context = _market_reads(uid, cfg)
    except Exception:
        context = {"status": "unavailable"}
    context["benchmark"] = _BENCHMARKS.get(cfg["market"])
    context["as_of"] = utc()
    breadth = {}
    for days in ("1", "5", "20"):
        values = [n for k in state["eligible"] if
                  (n := number(state["features"].get(k, {}).get(days))) is not None]
        if values:
            breadth[days] = dict(count=len(values), advancing_pct=round(sum(v > 0 for v in values)*100/len(values), 2),
                                 median_change_pct=round(median(values), 3))
    context["eligible_breadth"] = breadth
    return context


def _compare(history, ref, label):
    date = str((history or {}).get("date"))[:10]
    if ref.get("date") != date:
        ref = ref.get("prior", {})
    if not ref or ref.get("date") != date:
        return {}
    differences = {}
    for n in (1, 5, 20):
        move = number(history.get(str(n)))
        base = number(ref.get(f"change_{n}_pct"))
        if base is not None and move is not None:
            differences[f"vs_{label}_{n}_pp"] = round(move - base, 3)
    return differences


def _returns(data):
    rows = data.get("daily_close_volume", [])[-21:]
    return {(a[0], b[0]): b[1] / a[1] - 1 for a, b in zip(rows, rows[1:])
            if a[0] and b[0] and a[1] > 0 and b[1] > 0}


def _overlap(key, returns, held):
    # Match both ends of each return interval, including days when one name was suspended.
    comparisons = []
    for symbol in held:
        if symbol == key:
            continue
        sample = sorted(returns[key].keys() & returns[symbol].keys())
        if len(sample) < 12:
            continue
        try:
            value = correlation([returns[key][d] for d in sample], [returns[symbol][d] for d in sample])
        except StatisticsError:
            continue
        comparisons.append(dict(holding=symbol, matched_returns=len(sample), correlation=round(value, 3)))
    return sorted(comparisons, key=lambda x: -abs(x["correlation"]))[:3]


def relative_context(market, facts, context, weights=None):
    """Only compare positive like-for-like multiples among reviewed peers."""
    indices = context.get("indices", {}).get("series", {})
    held = [k for k, weight in (weights or {}).items() if k in facts and weight > 0]
    returns = {key: _returns(item["research"]) for key, item in facts.items()} if held else {}
    for key, item in facts.items():
        data = item["research"]
        profile = data.get("valuation") or {}
        sector = profile.get("sector")
        peers = [p["research"].get("valuation", {}) for k, p in facts.items() if k != key]
        relative = {}
        if held and (overlap := _overlap(key, returns, held)):
            relative["strongest_held_correlations_20d"] = overlap
        if sector:
            if market == "USStock" and _SECTORS.get(sector) in indices:
                relative["sector_etf"] = _SECTORS[sector]
                relative.update(_compare(item.get("history"), indices[_SECTORS[sector]], "sector"))
            for metric in ("trailingPE", "priceToBook"):
                own = number(profile.get(metric))
                values = [x for p in peers if p.get("sector") == sector and
                          (x := number(p.get(metric))) is not None and x > 0]
                if own and own > 0 and len(values) >= 2:
                    center = median(values)
                    relative[metric] = {"reviewed_sector_peers": len(values), "median": round(center, 3),
                                        "premium_pct": round((own / center - 1)*100, 2)}
        benchmark = context.get("benchmark")
        ref = indices.get(benchmark) or context.get(benchmark, {})
        relative.update(_compare(item.get("history"), ref, "benchmark"))
        if market == "Crypto":
            relative.update(_compare(item.get("history"), context.get("ETH/USDT", {}), "eth"))
        if relative:
            data["relative"] = relative
