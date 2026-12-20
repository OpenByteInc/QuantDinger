"""Comparable income statement periods from the isolated equity collector."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite

import requests

from .fundamentals import finite_number


def _prior_year(current: dict, prior: dict) -> bool:
    for key in ("period_end", "period_start"):
        if key not in current and key not in prior:
            continue
        if not current.get(key) or not prior.get(key):
            return False
        days = (date.fromisoformat(current[key]) - date.fromisoformat(prior[key])).days
        if not 357 <= days <= 373:
            return False
    return True


def _prior_quarter(current: dict, prior: dict) -> bool:
    if current["period_type"] != "quarterly":
        return False
    end = date.fromisoformat(current["period_end"])
    previous = date.fromisoformat(prior["period_end"])
    if not 76 <= (end - previous).days <= 106:
        return False
    if current.get("period_start"):
        return date.fromisoformat(current["period_start"]) == previous + timedelta(days=1)
    # Yahoo provides only the quarter length and end date.
    return (end.year - previous.year) * 12 + end.month - previous.month == 3


def _add_comparison(current: dict, prior: dict, basis: str) -> None:
    prefix = "prior_quarter_" if basis == "qoq" else "prior_"
    for metric, label in (("total_revenue", "revenue"), ("net_income", "net_income")):
        if metric not in current or metric not in prior or current[label + "_basis"] != prior[label + "_basis"]:
            continue
        previous = prior[metric]
        current["prior_quarter_end" if basis == "qoq" else "prior_year_end"] = prior["period_end"]
        current[prefix + metric] = previous
        if metric == "net_income":
            change = current[metric] - previous
            if isfinite(change):
                current["net_income_qoq_change" if basis == "qoq" else "net_income_change"] = change
        if previous > 0:
            growth = (current[metric] / previous - 1) * 100
            if isfinite(growth):
                current[f"{label}_{basis}_pct"] = round(growth, 4)
    if (prefix + "net_income" in current and prefix + "total_revenue" in current
            and "net_margin_pct" in current and "net_margin_pct" in prior):
        change = current["net_margin_pct"] - prior["net_margin_pct"]
        if isfinite(change):
            current["net_margin_qoq_change_pp" if basis == "qoq" else "net_margin_change_pp"] = round(change, 4)


def _compare(rows: list[dict]) -> list[dict]:
    """Only compare rows that remain visible, including the prior-year denominator."""
    selected = []
    for kind, limit in (("annual", 5), ("quarterly", 5), ("interim", 3)):
        matching = [row for row in rows if row["period_type"] == kind]
        selected.extend(sorted(matching, key=lambda row: row["period_end"], reverse=True)[:limit])
    selected.sort(key=lambda row: row["period_end"], reverse=True)
    for row in selected:
        if row.get("total_revenue", 0) > 0 and "net_income" in row:
            margin = row["net_income"] / row["total_revenue"] * 100
            if isfinite(margin):
                row["net_margin_pct"] = round(margin, 4)
    for index, row in enumerate(selected):
        for older in selected[index + 1:]:
            if any(row.get(key) != older.get(key) for key in ("currency", "period_type", "taxonomy")):
                continue
            if _prior_quarter(row, older):
                _add_comparison(row, older, "qoq")
            elif _prior_year(row, older):
                _add_comparison(row, older, "yoy")
                break
    return selected


def sec_periods(statements: dict, reporting_ends: dict, cik: str, preferred_currency: str | None) -> list[dict]:
    """Select one complete filing revision per period from validated Company Facts."""
    selected = {}
    for (kind, filing, end, start), values in statements.items():
        filed, accession, form, taxonomy, currency = filing
        if kind != "annual" and end != reporting_ends[accession]:
            continue
        rank = (filed, accession, "total_revenue" in values, "net_income" in values,
                currency == preferred_currency, currency == "USD")
        if (kind, end) in selected and selected[kind, end][0] >= rank:
            continue
        selected[kind, end] = (rank, filing, start)
    # Comparative figures in a newer release supersede the original amounts.
    for (kind, filing, end, start) in statements:
        if kind == "annual" or end == reporting_ends[filing[1]]:
            continue
        latest_end = reporting_ends[filing[1]]
        selected_release = selected.get((kind, latest_end))
        if (not selected_release or selected_release[1] != filing
                or not 357 <= (latest_end - end).days <= 373
                or not 357 <= (selected_release[2] - start).days <= 373):
            continue
        rank = selected_release[0]
        if (kind, end) not in selected or selected[kind, end][0] < rank:
            selected[kind, end] = (rank, filing, start)
    rows = []
    for (kind, end), (_, filing, start) in selected.items():
        filed, accession, form, taxonomy, currency = filing
        row = {
            "period_type": kind, "period_start": start.isoformat(), "period_end": end.isoformat(),
            "source": "sec_edgar", "taxonomy": taxonomy, "filed": filed.isoformat(), "form": form,
            "source_url": f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/",
            "currency": currency, "accession": accession,
        }
        income = statements[kind, filing, end, start]
        for metric, (tag, amount) in income.items():
            row[metric] = amount
            row["revenue_basis" if metric == "total_revenue" else "net_income_basis"] = tag
        rows.append(row)
    return _compare(rows)


_HK_METRICS = ("TotalRevenue", "OperatingRevenue", "NetIncome")
_HK_PERIODS = {"12M": "annual", "6M": "interim", "3M": "quarterly"}


def _yahoo_rows(results, ticker, today):
    periods = {}
    for series in results:
        if not isinstance(series, dict) or not isinstance(series.get("meta"), dict):
            continue
        if series["meta"].get("symbol") != [ticker]:
            continue
        for key, items in series.items():
            match = re.fullmatch(r"(annual|quarterly)(TotalRevenue|OperatingRevenue|NetIncome)", key)
            if not match or series["meta"].get("type") != [key] or not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("reportedValue"), dict):
                    continue
                kind = _HK_PERIODS.get(str(item.get("periodType")))
                currency = str(item.get("currencyCode") or "")
                if not kind or (kind == "annual") != (match[1] == "annual") or not re.fullmatch("[A-Z]{3}", currency):
                    continue
                try:
                    end = date.fromisoformat(item["asOfDate"])
                except (KeyError, TypeError, ValueError):
                    continue
                value = finite_number(item["reportedValue"].get("raw"))
                if end > today or value is None or (match[2] != "NetIncome" and value < 0):
                    continue
                data = periods.setdefault((kind, end, currency), {})
                data.setdefault(match[2], set()).add(value)

    rows = []
    for (kind, end, currency), data in periods.items():
        row = {
            "period_type": kind, "period_end": end.isoformat(), "currency": currency, "source": "yahoo",
            "source_url": f"https://finance.yahoo.com/quote/{ticker}/financials/",
        }
        for tag in _HK_METRICS:
            metric = "net_income" if tag == "NetIncome" else "total_revenue"
            values = data.get(tag, set())
            if metric not in row and len(values) == 1:
                row[metric] = next(iter(values))
                row["net_income_basis" if tag == "NetIncome" else "revenue_basis"] = tag
        if "net_income" in row or "total_revenue" in row:
            rows.append(row)
    return _compare(rows)


def _hk_periods(symbol: str, today: date, *, http_get=requests.get) -> list[dict]:
    if not re.fullmatch(r"[0-9]{5}\.HK", symbol) or not int(symbol[:5]):
        return []
    ticker = f"{int(symbol[:5]):04d}.HK"
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)
    response = http_get(
        f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{ticker}",
        params={"symbol": ticker, "period1": int((end - timedelta(days=6 * 366)).timestamp()),
                "period2": int(end.timestamp()),
                "type": ",".join(prefix + metric for prefix in ("annual", "quarterly") for metric in _HK_METRICS)},
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        timeout=(4, 5), allow_redirects=False,
    )
    response.raise_for_status()
    series = response.json().get("timeseries") or {}
    return [] if series.get("error") else _yahoo_rows(series.get("result") or [], ticker, today)


def collect_periods(batch, market, today, financials=None):
    """Use the same US issuer response or one cached HK statement request."""
    if market == "USStock":
        return (financials or {}).get("periods") or []
    if market == "HKStock":
        return batch.fetch("financial_periods", "yahoo", lambda: _hk_periods(batch.symbol, today), 21600) or []
    return []
