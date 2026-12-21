"""Read-only summaries from evidence already linked to a professional report."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime

from app.research.fundamentals import finite_number

from .evidence_locales import evidence_text
from .narrative import missing_narrative


def _obj(value):
    return value if isinstance(value, dict) else {}


def _rows(value):
    return value if isinstance(value, list) else []


def _number(value):
    if value and abs(value) < 0.0001:
        return f"{value:.7g}"
    return f"{value:,.8f}".rstrip("0").rstrip(".")


def _level(value):
    return f"{value:,.2f}" if abs(value) >= 100 else _number(value)


def _amount(row):
    number = finite_number(row.get("value"))
    if number is None:
        return ""
    return f"{_number(number)} {row.get('currency') or ''}".strip()


def _within_snapshot_window(row, snapshot):
    observed = row.get("as_of")
    collected = snapshot.get("retrieved_at") or row.get("retrieved_at")
    limit = finite_number(row.get("freshness_limit_seconds"))
    if not observed or not collected:
        return limit is None
    try:
        end = datetime.fromisoformat(str(collected).replace("Z", "+00:00"))
        start = datetime.fromisoformat(str(observed).replace("Z", "+00:00"))
        age = (end - start).total_seconds()
    except (TypeError, ValueError, OverflowError):
        return False
    return age >= 0 and (limit is None or age <= limit)


def _observations(report, snapshot):
    quality = _obj(report.get("data_quality"))
    exclude = _rows(quality.get("invalid_evidence_ids")) + _rows(quality.get("stale_evidence_ids"))
    conflicts = _rows(quality.get("conflicting_metrics"))
    rows = {}
    for item in _rows(snapshot.get("observations")):
        row = _obj(item)
        ref, metric = row.get("evidence_id"), row.get("metric")
        if not isinstance(ref, str) or not ref or not isinstance(metric, str) or not metric:
            continue
        if ref in exclude or metric in conflicts or row.get("quality_flags"):
            continue
        if _within_snapshot_window(row, snapshot):
            rows[ref] = row
    return rows


def _technical(rows, strings, snapshot):
    price_row = rows.get("quote.price") or {}
    price = finite_number(price_row.get("value"))
    ma = finite_number(rows.get("indicator.moving_averages.ma20", {}).get("value"))
    change = finite_number(rows.get("quote.changePercent", {}).get("value"))
    rsi = finite_number(rows.get("indicator.rsi.value", {}).get("value"))
    facts, details = [], []
    if price is not None:
        instrument = _obj(snapshot.get("instrument"))
        display_price = _number(price) if instrument.get("market") == "Forex" else _amount(price_row)
        facts.append(strings["price"].format(price=display_price))
    if price is not None and change is not None:
        facts.append(strings["change"].format(change=f"{change:+.2f}"))
    if price is not None and price > 0 and ma and ma > 0 and price != ma:
        gap = abs(price / ma - 1) * 100
        if 0.005 <= gap < 1e6:
            facts.append(strings["above" if price > ma else "below"].format(mean=_level(ma), gap=f"{gap:.2f}"))
            if change and (price - ma) * change < 0:
                details.append(strings["bounce" if change > 0 else "pullback"])
    if rsi is not None and 0 <= rsi <= 100:
        details.append(f"RSI {_number(rsi)}" + strings["end"])
    low = finite_number(rows.get("indicator.levels.support", {}).get("value"))
    high = finite_number(rows.get("indicator.levels.resistance", {}).get("value"))
    if low is not None and high is not None and low < high:
        details.append(strings["range"].format(low=_level(low), high=_level(high)))
    return ([strings["sep"].join(facts) + strings["end"]] if facts else []) + details


def _has_yoy_basis(snapshot, row, growth):
    equity = _obj(_obj(snapshot.get("collection")).get("equity"))
    statements = _obj(_obj(equity.get("fundamental")).get("financial_statements"))
    quarter = _obj(statements.get("latest_quarter"))
    previous = _obj(quarter.get("prior_year_quarter"))
    prior = finite_number(previous.get("total_revenue"))
    current = finite_number(row.get("value"))
    if not prior or prior < 0 or current is None or quarter.get("period_end") != row.get("period_end"):
        return False
    if previous.get("currency", quarter.get("currency")) != row.get("currency"):
        return False
    try:
        end = date.fromisoformat(str(row["period_end"]))
        start = date.fromisoformat(str(previous.get("period_end")))
    except (ValueError, KeyError):
        return False
    return (
        350 <= (end - start).days <= 380
        and quarter.get("currency") == row.get("currency")
        and quarter.get("period_start") == row.get("period_start")
        and abs((current / prior - 1) * 100 - growth) < 0.01
    )


def _period_summary(rows, strings):
    periods = []
    seen = set()
    for row in rows.values():
        if row.get("unit") != "income_comparison":
            continue
        data = _obj(row.get("value"))
        kind = data.get("period_type")
        key = {"quarterly": "latest_quarter", "annual": "latest_annual", "interim": "interim",
               "ttm": "ttm"}.get(kind) if isinstance(kind, str) else None
        currency, end = row.get("currency"), row.get("period_end")
        if not key or key in seen or not currency or currency != data.get("currency") or not end or end != data.get("period_end"):
            continue
        facts = []
        for field, label in (("total_revenue", "sales"), ("net_income", "profit")):
            amount = finite_number(data.get(field))
            if amount is not None:
                facts.append(strings[label].format(value=f"{_number(amount)} {currency}"))
        if not facts:
            continue
        for field, label in (("revenue_yoy_pct", "yoy"), ("net_income_yoy_pct", "income_change"),
                             ("net_margin_pct", "margin"), ("net_margin_change_pp", "margin_change")):
            rate = finite_number(data.get(field))
            if rate is not None and (label == "margin" or data.get("prior_year_end")):
                facts.append(strings[label].format(value=f"{rate:.2f}"))
        source = "SEC" if row.get("source") == "sec_edgar" else str(row.get("source") or "")
        prefix = " · ".join(filter(None, (source, str(end), strings[key])))
        periods.append(prefix + " " + strings["sep"].join(facts) + strings["end"])
        seen.add(key)
    return periods


def _financial(rows, strings, snapshot):
    periods = _period_summary(rows, strings)
    if periods:
        return periods
    for period in ("latest_quarter", "latest_report", "latest_annual", "ttm"):
        prefix = f"financial.{period}."
        sales = rows.get(prefix + "income_statement.total_revenue", {})
        profit = rows.get(prefix + "income_statement.net_income", {})
        anchor = next((row for row in (sales, profit) if row.get("period_end") and row.get("currency") and _amount(row)), None)
        if not anchor:
            continue
        end = anchor["period_end"]
        facts = []
        values = {}
        for label, item in (("sales", sales), ("profit", profit)):
            if all(item.get(key) == anchor.get(key) for key in ("currency", "period_start", "period_end", "source")) and _amount(item):
                values[label] = finite_number(item["value"])
                facts.append(strings[label].format(value=_amount(item)))
        for label, key in (("yoy", "revenue_growth"), ("margin", "profit_margin")):
            ratio = rows.get(prefix + "derived." + key, {})
            value = finite_number(ratio.get("value"))
            if value is None or ratio.get("unit") != "percent" or not values.get("sales"):
                continue
            if any(ratio.get(key) != anchor.get(key) for key in ("period_start", "period_end", "source")):
                continue
            if label == "yoy" and (period != "latest_quarter" or not _has_yoy_basis(snapshot, sales, value)):
                continue
            if label == "margin" and ("profit" not in values or abs(values["profit"] / values["sales"] * 100 - value) >= 0.01):
                continue
            facts.append(strings[label].format(value=f"{value:.2f}"))
        source = str(anchor.get("source") or "")
        if source == "sec_edgar":
            source = "SEC"
        header = " · ".join(filter(None, [source, str(end), strings[period]]))
        return [header + " " + strings["sep"].join(facts) + strings["end"]]
    annual = [item for key, item in rows.items() if key.startswith("annual_revenue.")
              and item.get("currency") and item.get("period_end") and _amount(item)]
    if annual:
        row = max(annual, key=lambda item: str(item["period_end"]))
        return [strings["annual"].format(date=row["period_end"], value=_amount(row))]
    return _valuation(rows, strings)


def _valuation(rows, strings):
    facts = []
    for key in ("market_cap", "hk_market_cap"):
        row = rows.get(key, {})
        if row.get("unit") == "currency" and row.get("currency") and (finite_number(row.get("value")) or 0) > 0:
            facts.append(strings[key].format(value=_amount(row)))
    for key in ("pe_ratio", "pb_ratio", "revenue_growth_rolling_qoq"):
        row = rows.get(key, {})
        value = finite_number(row.get("value"))
        units = ("percent",) if key.endswith("qoq") else ("multiple", "ratio")
        if value is not None and row.get("unit") in units:
            facts.append(strings[key].format(value=f"{value:.2f}"))
    return [strings["sep"].join(facts) + strings["end"]] if facts else []


def _news(rows, strings, _snapshot):
    for item in rows.values():
        event = _obj(item.get("value"))
        title = event.get("title")
        if item.get("category") != "news" or event.get("asset_relevance") != "direct" or not isinstance(title, str):
            continue
        title = " ".join(title.split())
        if not title or "<" in title or ">" in title:
            continue
        published = str(item.get("as_of") or "")[:10] if event.get("publication_time_known") else ""
        source = str(event.get("publisher") or item.get("source") or "")
        if source and len(title) > len(source) + 3:
            title = title.removesuffix(f" - {source}")
        label = " · ".join(filter(None, [strings["news"], published, source]))
        excerpt = title if len(title) <= 200 else title[:199] + "…"
        lines = [f"{label} “{excerpt}”" + strings["end"]]
        if not event.get("summary") or event.get("evidence_depth") == "headline":
            lines.append(strings["headline"])
        window = _obj(event.get("observed_window"))
        delta = finite_number(window.get("return_pct"))
        if delta is not None and window.get("base_session") and window.get("first_session"):
            lines.append(strings["event_window"].format(
                base=window["base_session"], day=window["first_session"], delta=f"{delta:+.2f}",
            ))
        return lines
    return []


def filing_details(filings, language):
    """Describe only the forms in the index, never infer trades from submission counts."""
    forms = Counter(str(_obj(item).get("form") or "").upper() for item in filings)
    forms = {key: count for key, count in forms.items() if key in {"8-K", "10-Q", "10-K", "4", "6-K", "20-F"}}
    if not forms:
        return ""
    strings = evidence_text(language)
    items = strings["sep"].join(f"{'Form 4' if key == '4' else key} × {count}" for key, count in forms.items())
    lines = [strings["filings"].format(items=items)]
    if "4" in forms:
        lines.append(strings["ownership"])
    elif not any(_obj(item).get("evidence_depth") == "document_excerpt" and _obj(item).get("summary") for item in filings):
        lines.append(strings["index"])
    return strings["space"].join(lines)


def _futures(rows, strings, snapshot):
    if _obj(snapshot.get("instrument")).get("market") != "Futures":
        return []
    facts = []
    curve = rows.get("futures.curve", {})
    spread = finite_number(_obj(curve.get("value")).get("front_to_next_spread_pct"))
    if spread is not None and isinstance(curve.get("as_of"), str) and curve["as_of"]:
        facts.append(strings["curve_spread"].format(day=curve["as_of"][:10], value=spread))
    row = rows.get("futures.positioning", {})
    position = _obj(row.get("value"))
    net = finite_number(position.get("net_contracts"))
    if (position.get("participant_group") == "money_manager" and net is not None and net.is_integer()
            and isinstance(row.get("as_of"), str) and row["as_of"]):
        facts.append(strings["managed_net"].format(day=row["as_of"][:10], value=net))
    return facts


def _crypto(rows, strings, snapshot):
    if _obj(snapshot.get("instrument")).get("market") != "Crypto":
        return []
    facts = []
    volume = rows.get("crypto.volume_change_24h", {})
    change = finite_number(volume.get("value"))
    if volume.get("unit") == "percent" and change is not None:
        facts.append(strings["volume_change"].format(value=change))
    ratio = rows.get("crypto.long_short_ratio", {})
    value = finite_number(ratio.get("value"))
    if ratio.get("unit") == "ratio" and value is not None and value >= 0:
        facts.append(strings["long_short"].format(value=value))
    return facts


_SECTIONS = {
    "technical": _technical, "fundamental": _financial, "news_sentiment": _news,
    "futures_curve_positioning": _futures, "crypto_market_structure": _crypto,
}


def _recover(report):
    if report.get("schema_version") not in ("1.0", "professional_report_v1"):
        return report
    snapshot = _obj(report.get("evidence_snapshot"))
    dimensions = _rows(report.get("dimensions"))
    if not snapshot or not dimensions:
        return report
    subject, source = _obj(report.get("instrument")), _obj(snapshot.get("instrument"))
    if subject.get("identity_verified") is False or source.get("identity_verified") is False:
        return report
    if any(subject.get(k) and source.get(k) and subject[k] != source[k] for k in ("market", "symbol", "canonical_symbol")):
        return report
    need_summary = missing_narrative(report.get("executive_summary"))
    view = _obj(report.get("research_view"))
    need_timing = (not view.get("opportunity") and view.get("bull_case") and view.get("bear_case")
                   and _obj(report.get("decision_profile")).get("decision") == "HOLD")
    if not need_timing and not need_summary and not any(missing_narrative(_obj(item).get("narrative")) for item in dimensions):
        return report
    strings = evidence_text(report.get("language"))
    observations = _observations(report, snapshot)
    updated, highlights, repaired = list(dimensions), {}, []
    for index, value in enumerate(dimensions):
        item = _obj(value)
        key = str(item.get("key") or "")
        if key not in _SECTIONS or (not need_summary and not missing_narrative(item.get("narrative"))):
            continue
        rows = {observations[ref]["metric"]: observations[ref] for ref in _rows(item.get("evidence_refs"))
                if isinstance(ref, str) and ref in observations}
        sentences = _SECTIONS[key](rows, strings, snapshot)
        if not sentences:
            continue
        if key in {"technical", "fundamental", "news_sentiment"}:
            highlights[key] = sentences[0]
        if missing_narrative(item.get("narrative")):
            text = strings["label"] + " · " + strings["space"].join(sentences)
            updated[index] = {**item, "narrative": text}
            repaired.append(key)
    result = {}
    if repaired:
        result["dimensions"] = updated
    if need_timing:
        levels = {row["metric"]: row for row in observations.values()
                  if row["metric"] in {"indicator.levels.support", "indicator.levels.resistance"}}
        lines = _technical(levels, strings, snapshot)
        if lines:
            result["research_view"] = {**view, "opportunity": {
                "status": "wait_confirmation",
                "rationale": strings["label"] + " · " + lines[0],
                "evidence_refs": [row["evidence_id"] for row in levels.values()],
            }}
            repaired.append("research_view.opportunity")
    if need_summary and highlights:
        main = [highlights[k] for k in ("technical", "fundamental") if k in highlights]
        result["executive_summary"] = strings["label"] + " · " + strings["space"].join(main or list(highlights.values()))
        repaired.append("executive_summary")
    if not repaired:
        return report
    result["methodology"] = {**_obj(report.get("methodology")), "evidence_summary_sections": repaired}
    return {**report, **result}


def recover_report(value):
    """Return a display copy only if evidence can fill a gap. Never change the archived payload."""
    if not isinstance(value, dict):
        return value
    for key in ("report", "professional_report"):
        if isinstance(value.get(key), dict):
            updated = _recover(value[key])
            return value if updated is value[key] else {**value, key: updated}
    return _recover(value)
