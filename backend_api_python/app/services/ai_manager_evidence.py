"""Bounded, structured evidence and a receipt for each model input."""
from __future__ import annotations

import hashlib
import json
import math
from contextvars import ContextVar

REVIEW_VERSION = "investment-research-v4"
receipts = ContextVar("investment_receipts", default=None)


def record_input(stage, model, messages):
    ledger = receipts.get()
    if ledger is None:
        return
    content = json.loads(messages[1]["content"])
    encoded = json.dumps(messages, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    research = {key: row.get("research", {}) for key, row in content.get("instruments", {}).items()}
    context = content.get("market_context") or {}
    journal = content.get("portfolio", {}).get("journal") or {}
    sources = {key: [x["ref"] for x in journal.get(key, [])]
               for key in ("memories", "tests", "trades", "reflections", "conclusions")}
    sources["style"] = (journal.get("style") or {}).get("ref")
    sources["recalled"] = [x["ref"] for q in journal.get("recall", []) for x in q["matches"] + q["trades"]]
    ledger.append({**({"journal": sources} if journal else {}), "stage": stage, "model": model, "version": REVIEW_VERSION,
                   "sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded),
                   "time_utc": content.get("time_utc"), "compression": content.get("compression", 0),
                   "universe_size": len(content.get("universe", [])),
                   "benchmark": context.get("benchmark"),
                   "market_sources": sorted(context),
                   "research": {key: sorted(item) for key, item in research.items()},
                   "snapshots": {key: fields(item, "as_of snapshot_id status history_source missing")
                                 for key, item in research.items()}})


def record_reply(stage, raw):
    """Fingerprint even a malformed answer without storing provider text."""
    ledger = receipts.get()
    if ledger and ledger[-1]["stage"] == stage and isinstance(raw, str):
        ledger[-1]["reply_sha256"] = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def fields(row, names):
    if not isinstance(row, dict):
        return {}
    return {k: row[k] for k in names.split() if row.get(k) is not None}


def bounded(value, *, chars=280, items=6, depth=5):
    """Shorten prose and lists, never slice serialized values or turn missing numbers into zero."""
    def visit(obj, level):
        if isinstance(obj, str):
            return obj if len(obj) <= chars else obj[:chars].rstrip() + "…"
        if isinstance(obj, float) and not math.isfinite(obj):
            return None
        if isinstance(obj, (str, int, float, bool)) or obj is None:
            return obj
        if level <= 0:
            return None
        if isinstance(obj, dict):
            return {k: v for k, child in obj.items() if (v := visit(child, level - 1)) is not None}
        if isinstance(obj, (list, tuple)):
            return [visit(x, level - 1) for x in obj[:items]]
        return str(obj)[:chars]
    return visit(value, depth)


def financials(report):
    data = report.get("fundamental") or {}
    result = fields(data, "source financial_currency market_cap hk_market_cap pe_ratio pb_ratio dividend_yield "
                    "gross_margin profit_margin roe roa debt_to_equity liabilities_to_equity current_ratio "
                    "free_cash_flow revenue_growth revenue_growth_rolling_qoq earnings_growth_rolling_qoq")
    meta = {k: fields(v, "unit currency period_type period_end source") for k, v in
            (data.get("field_metadata") or {}).items() if k in result}
    if meta:
        result["basis"] = meta
    for name, statement in (data.get("financial_statements") or {}).items():
        if name not in ("latest_quarter", "latest_annual", "latest_report", "ttm"):
            continue
        section = fields(statement, "period_type period_end currency source")
        for group, metrics in (
            ("income_statement", "total_revenue net_income gross_profit operating_income diluted_eps"),
            ("balance_sheet", "total_assets total_liabilities total_equity cash_and_equivalents total_debt"),
            ("cash_flow", "operating_cash_flow capital_expenditure free_cash_flow"),
        ):
            values = fields(statement.get(group), "period_end currency " + metrics)
            if values:
                section[group] = values
        if section:
            result[name] = section
    return result


def project(report):
    periods = [fields(row, "period_type period_start period_end filed currency source method accession form "
                           "revenue_basis net_income_basis total_revenue net_income "
                           "attributable_net_income revenue_yoy_pct net_margin_pct net_income_yoy_pct")
               for row in (report.get("financial_periods") or [])[:8]]
    data = {"financial_periods": periods, "fundamental": financials(report),
            **fields(report, "news events options macro macro_series")}
    for name in ("events", "news"):
        if name in data:
            data[name] = [fields(r, "headline datetime source form filing_date event_id evidence_depth summary url")
                          for r in data[name]]
    return bounded({k: v for k, v in data.items() if v}, items=8)


def compact(data, level):
    """Compress all names fairly, keeping dated numbers and the execution envelope separate."""
    keep = fields(data, "status as_of snapshot_id history_source daily_sma")
    if data.get("daily_close_volume"):
        keep["daily_close_volume"] = data["daily_close_volume"][-(6 if level == 1 else 1):]
    if level >= 4:
        return keep
    if level == 1:
        reduced = bounded({k: v for k, v in data.items() if k not in keep}, chars=120, items=2, depth=6)
        return {**reduced, **keep}
    metrics = "last_bar change_5_pct rsi14 atr14 histogram cmf20_proxy" if level == 2 else "last_bar rsi14 histogram"
    for name, frame in data.get("technical", {}).items():
        keep.setdefault("technical", {})[name] = fields(frame, metrics)
    if level == 3:
        if data.get("financial_periods"):
            keep["financial_periods"] = bounded(data["financial_periods"], items=1, chars=70)
        for key, names in (("valuation", "sector trailingPE priceToBook regularMarketTime"),
                           ("fundamental", "financial_currency pe_ratio pb_ratio profit_margin roe"),
                           ("spot_book", "timestamp_ms venue spread_bps bid_share_pct"),
                           ("relative", "sector_etf vs_sector_5_pp vs_benchmark_5_pp vs_eth_5_pp"),
                           ("southbound", "date holding_change_pct_1d scope")):
            if (values := fields(data.get(key), names)):
                keep[key] = values
        for key in ("news", "events", "items"):
            if data.get(key):
                keep[key] = bounded(data[key], chars=72, items=1)
        derivative = data.get("derivatives", {})
        if derivative:
            keep["derivatives"] = {**fields(derivative, "source stats_time retrieved_at"),
                                   "metrics": {k: fields(v, "value unit venue") for k, v in
                                               derivative.get("metrics", {}).items()}}
        return keep
    for name in ("financial_periods", "news", "events", "macro_series", "items"):
        if data.get(name):
            keep[name] = bounded(data[name], chars=80, items=1)
    for name in ("valuation", "macro", "relative", "flows", "derivatives", "options", "fundamental",
                 "spot_book", "southbound", "missing"):
        if data.get(name):
            keep[name] = bounded(data[name], chars=80, items=12 if name == "missing" else 1, depth=4)
    return keep
