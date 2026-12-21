"""Comparable income statement periods from the isolated equity collector."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from math import isfinite

import requests

from .fundamentals import finite_number

_METRICS = {"total_revenue": "revenue", "net_income": "net_income",
            "attributable_net_income": "attributable_net_income"}


def _compatible(first, other):
    return all(first.get(key) == other.get(key)
               for key in ("source", "currency", "taxonomy", "fiscal_year_end"))


def _combine(positive, negative):
    """Add/subtract only the same concept from the same set of statements."""
    inputs = positive + negative
    row = {}
    if any(not _compatible(positive[0], item) for item in inputs):
        return row
    for key, name in _METRICS.items():
        basis = name + "_basis"
        if not positive[0].get(basis) or any(
                key not in item or item.get(basis) != positive[0][basis] for item in inputs):
            continue
        value = sum(item[key] for item in positive) - sum(item[key] for item in negative)
        if isfinite(value) and (key != "total_revenue" or value >= 0):
            row[key], row[basis] = value, positive[0][basis]
    return row


def _next_day(row):
    return (date.fromisoformat(row["period_end"]) + timedelta(days=1)).isoformat()


def _derived_quarter(current, earlier):
    if not earlier or current["period_start"] != earlier[0]["period_start"]:
        return None
    start = _next_day(earlier[-1])
    if not 75 <= (date.fromisoformat(current["period_end"]) - date.fromisoformat(start)).days <= 105:
        return None
    metrics = _combine([current], earlier)
    if not metrics:
        return None
    identity = {key: current[key] for key in ("period_end", "taxonomy", "fiscal_year_end", "currency",
                                              "source_url", "source", "accession", "filed", "form") if key in current}
    return {**identity, **metrics, "period_type": "quarterly", "period_start": start,
            "method": "fiscal_ytd_minus_prior_periods",
            "component_period_ends": [current["period_end"], *(r["period_end"] for r in earlier)]}


def _trailing_period(latest, rows):
    if not latest.get("period_start"):
        return None
    end = latest["period_end"]
    kind = latest["period_type"]
    if kind == "annual":
        positive, negative, start, method = [latest], [], latest["period_start"], "fiscal_year"
    elif kind == "quarterly":
        positive = [row for row in rows if row["period_type"] == kind][:4]
        if len(positive) != 4 or any(not _prior_quarter(a, b) for a, b in zip(positive, positive[1:])):
            return None
        start, negative, method = positive[-1]["period_start"], [], "four_consecutive_quarters"
    else:
        annual = next((r for r in rows if r["period_type"] == "annual" and
                       _next_day(r) == latest["period_start"]), None)
        previous = next((r for r in rows if r["period_type"] == kind and _prior_year(latest, r)), None)
        if not annual or not previous or annual["period_start"] != previous["period_start"]:
            return None
        positive, negative = [latest, annual], [previous]
        start, method = _next_day(previous), "annual_plus_current_interim_minus_prior_interim"
    metrics = _combine(positive, negative)
    if not metrics or not 357 <= (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 <= 373:
        return None
    if metrics.get("total_revenue", 0) > 0 and "net_income" in metrics:
        margin = metrics["net_income"] / metrics["total_revenue"] * 100
        if isfinite(margin):
            metrics["net_margin_pct"] = round(margin, 4)
    return {**metrics, "period_start": start, "period_end": end, "currency": latest["currency"],
            "method": method, "component_period_ends": [r["period_end"] for r in positive + negative]}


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
    for metric, label in _METRICS.items():
        if metric not in current or metric not in prior or current[label + "_basis"] != prior[label + "_basis"]:
            continue
        previous = prior[metric]
        current["prior_quarter_end" if basis == "qoq" else "prior_year_end"] = prior["period_end"]
        current[prefix + metric] = previous
        if metric != "total_revenue":
            change = current[metric] - previous
            if isfinite(change):
                current[label + ("_qoq_change" if basis == "qoq" else "_change")] = change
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
            if row["period_type"] != older["period_type"] or not _compatible(row, older):
                continue
            if _prior_quarter(row, older):
                _add_comparison(row, older, "qoq")
            elif _prior_year(row, older):
                _add_comparison(row, older, "yoy")
                break
    for row in selected:
        if row["period_end"] != selected[0]["period_end"]:
            break
        if _compatible(row, selected[0]) and (ttm := _trailing_period(row, selected)):
            selected[0]["ttm"] = ttm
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
    # SEC issuers often publish only a full year in the 10-K. Fill Q4 only
    # when three contiguous standalone quarters account for its entire prefix.
    quarters = {r["period_start"]: r for r in rows if r["period_type"] == "quarterly"}
    reported = {r["period_end"] for r in quarters.values()}
    for annual in [r for r in rows if r["period_type"] == "annual" and r["period_end"] not in reported]:
        earlier = []
        start = annual["period_start"]
        for _ in range(3):
            if start not in quarters:
                break
            earlier.append(quarters[start])
            start = _next_day(earlier[-1])
        if len(earlier) == 3 and (q4 := _derived_quarter(annual, earlier)):
            rows.append(q4)
    return _compare(rows)


_HK_METRICS = ("TotalRevenue", "OperatingRevenue", "NetIncome")
_HK_PERIODS = {"12M": "annual", "6M": "interim", "3M": "quarterly", "TTM": "ttm"}


def _yahoo_rows(results, ticker, today):
    periods = {}
    for series in results:
        if not isinstance(series, dict) or not isinstance(series.get("meta"), dict):
            continue
        if series["meta"].get("symbol") != [ticker]:
            continue
        for key, items in series.items():
            match = re.fullmatch(r"(annual|quarterly|trailing)(TotalRevenue|OperatingRevenue|NetIncome)", key)
            if not match or series["meta"].get("type") != [key] or not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("reportedValue"), dict):
                    continue
                kind = _HK_PERIODS.get(str(item.get("periodType")))
                currency = str(item.get("currencyCode") or "")
                if (not kind or (kind == "annual") != (match[1] == "annual")
                        or (kind == "ttm") != (match[1] == "trailing") or not re.fullmatch("[A-Z]{3}", currency)):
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
    history = _compare(rows)
    trailing = max((r for r in rows if r["period_type"] == "ttm"), default=None, key=lambda r: r["period_end"])
    if trailing and (not history or trailing["period_end"] >= history[0]["period_end"]):
        # A rolling amount does not by itself establish how much was earned in H1.
        if not history or trailing["period_end"] != history[0]["period_end"]:
            history.insert(0, trailing)
        elif history[0]["period_type"] != "annual" and trailing["currency"] == history[0]["currency"]:
            history.insert(1, trailing)
    return history


def _hk_periods(symbol: str, today: date, *, http_get=requests.get) -> list[dict]:
    if not re.fullmatch(r"[0-9]{5}\.HK", symbol) or not int(symbol[:5]):
        return []
    ticker = f"{int(symbol[:5]):04d}.HK"
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)
    response = http_get(
        f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{ticker}",
        params={"symbol": ticker, "period1": int((end - timedelta(days=6 * 366)).timestamp()),
                "period2": int(end.timestamp()),
                "type": ",".join(prefix + metric for prefix in ("annual", "quarterly", "trailing") for metric in _HK_METRICS)},
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        timeout=(4, 5), allow_redirects=False,
    )
    response.raise_for_status()
    series = response.json().get("timeseries") or {}
    return [] if series.get("error") else _yahoo_rows(series.get("result") or [], ticker, today)


_HK_CATALOG = "RPT_CUSTOM_HKF10_APPFN_INCOME_SUMMARY"
_HK_INCOME = "RPT_HKF10_FN_INCOME_PC"
_HK_TYPES = {
    "一季报": ("003", "quarterly", 76, 106),
    "中报": ("002", "interim", 166, 198),
    "三季报": ("004", "nine_months", 255, 290),
    "年报": ("001", "annual", 357, 373),
}
# The F10 income table is explicitly in CNY, including foreign statements.
# Only use its amounts when the original income statement is in that unit.
_HK_ITEMS = {
    "营运收入": ("total_revenue", {"004001999"}),
    "经营收入总额": ("total_revenue", {"001003999", "002003999"}),
    "除税后溢利": ("net_income", {"004012999", "001012999", "002013999"}),
    "股东应占溢利": ("attributable_net_income", {"004025002", "001025002", "002014002"}),
}


def _hk_data(symbol, report, today):
    columns = "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,START_DATE,REPORT_DATE,FISCAL_YEAR,"
    query = f'(SECUCODE="{symbol}")'
    if report == _HK_CATALOG:
        columns += "CURRENCY,ACCOUNT_STANDARD,REPORT_TYPE"
    else:
        columns += "DATE_TYPE_CODE,ORG_CODE,STD_ITEM_CODE,STD_ITEM_NAME,AMOUNT"
        query += f"(REPORT_DATE>='{today.year - 5}-01-01')"
    response = requests.get(
        "https://datacenter.eastmoney.com/securities/api/data/v1/get",
        params={"reportName": report, "columns": columns, "filter": query,
                "pageNumber": "1", "pageSize": "1000", "sortTypes": "-1",
                "sortColumns": "REPORT_DATE", "source": "F10", "client": "PC"},
        timeout=(4, 5), allow_redirects=False,
    )
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 2_000_000:
        return []
    data = (response.json().get("result") or {}).get("data") or []
    if report == _HK_CATALOG:
        data = data[0].get("REPORT_LIST") if len(data) == 1 else []
    return [item for item in data or [] if isinstance(item, dict) and item.get("SECUCODE") == symbol]


def _hk_catalog(symbol, today):
    periods = {}
    for item in _hk_data(symbol, _HK_CATALOG, today):
        info = _HK_TYPES.get(item.get("REPORT_TYPE"))
        standard = item.get("ACCOUNT_STANDARD")
        year_end = item.get("FISCAL_YEAR")
        if not (info and standard and year_end):
            continue
        try:
            start = date.fromisoformat(item["START_DATE"][:10])
            end = date.fromisoformat(item["REPORT_DATE"][:10])
            if item.get("NOTICE_DATE") and not end <= date.fromisoformat(item["NOTICE_DATE"][:10]) <= today:
                continue
        except (KeyError, TypeError, ValueError):
            continue
        code, kind, low, high = info
        if end > today or not low <= (end - start).days + 1 <= high:
            continue
        if item.get("CURRENCY") != "人民币":
            periods[end] = None
            continue
        row = {"period_type": kind, "period_start": start.isoformat(), "period_end": end.isoformat(),
               "source": "eastmoney", "currency": "CNY", "taxonomy": standard, "fiscal_year_end": year_end,
               "source_url": "https://emweb.securities.eastmoney.com/PC_HKF10/FinancialAnalysis/index"
                             f"?type=web&code={symbol[:5]}", "report_code": code}
        if item.get("NOTICE_DATE"):
            row["filed"] = item["NOTICE_DATE"][:10]
        if periods.setdefault(end, row) != row:
            periods[end] = None
    if not periods or not periods[max(periods)]:
        return []
    return [row for row in periods.values() if row]


def _hk_income(symbol, today, periods):
    matches = {(r["period_end"], r["period_start"], r["report_code"], r["fiscal_year_end"]): r
               for r in periods}
    amounts = {}
    for item in _hk_data(symbol, _HK_INCOME, today):
        key = (str(item.get("REPORT_DATE"))[:10], str(item.get("START_DATE"))[:10],
               item.get("DATE_TYPE_CODE"), item.get("FISCAL_YEAR"))
        field = _HK_ITEMS.get(item.get("STD_ITEM_NAME"))
        code = item.get("STD_ITEM_CODE")
        if key not in matches or not field or code not in field[1]:
            continue
        metric = field[0]
        value = finite_number(item.get("AMOUNT"))
        if value is not None and (metric != "total_revenue" or value >= 0):
            amounts.setdefault(key, {}).setdefault(metric, set()).add((code, value))

    statements = {}
    for key, fields in amounts.items():
        row = matches[key].copy()
        for metric, values in fields.items():
            if len(values) == 1:
                row[_METRICS[metric] + "_basis"], row[metric] = next(iter(values))
        if any(metric in row for metric in _METRICS):
            statements[row["period_start"], row["period_type"]] = row
    # The source's third-quarter report covers nine months. Only the
    # difference with the same fiscal year's interim is a standalone Q3.
    rows = [row for row in statements.values() if row["period_type"] != "nine_months"]
    preceding = {"interim": "quarterly", "nine_months": "interim", "annual": "nine_months"}
    for (start, kind), row in statements.items():
        prior = statements.get((start, preceding.get(kind)))
        if prior and (quarter := _derived_quarter(row, [prior])):
            rows.append(quarter)
    newest = max((date.fromisoformat(row["period_end"]) for row in rows), default=today)
    return _compare([row for row in rows if row["period_type"] != "quarterly"
                     or (newest - date.fromisoformat(row["period_end"])).days <= 550])


def collect_periods(batch, market, today, financials=None, *, include_hk_reports=False):
    """Keep report reads within the isolated collector's per-provider cache and quota."""
    if market == "USStock":
        return (financials or {}).get("periods") or []
    if market == "HKStock":
        rows = []
        if include_hk_reports and re.fullmatch(r"[0-9]{5}\.HK", batch.symbol) and int(batch.symbol[:5]):
            periods = batch.fetch("hk_report_periods", "eastmoney", lambda: _hk_catalog(batch.symbol, today), 21600)
            if periods:
                rows = batch.fetch("hk_income", "eastmoney", lambda: _hk_income(batch.symbol, today, periods), 21600) or []
                if rows and rows[0]["period_type"] != "annual" and rows[0]["period_end"] == max(
                        p["period_end"] for p in periods):
                    return rows
        alternate = batch.fetch("financial_periods", "yahoo", lambda: _hk_periods(batch.symbol, today), 21600) or []
        if not rows:
            return alternate
        # Preserve fresher or same-date original quarters without blending providers in arithmetic.
        additions = [r for r in alternate if r["currency"] == rows[0]["currency"]
                     and (r["period_end"] > rows[0]["period_end"] or
                          (r["period_end"] == rows[0]["period_end"] and r["period_type"] == "quarterly"
                           and not any(x["period_type"] == "quarterly" and x["period_end"] == r["period_end"]
                                       for x in rows)))]
        return (additions + rows)[:15]
    return []
