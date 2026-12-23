"""Compose evidence-backed equity explanations without changing scores or trading plans."""

from app.research.fundamentals import finite_number

from .evidence_locales import evidence_text
from .narrative import missing_narrative


def _comparison_lines(observations, strings):
    lines = []
    for item in observations:
        if item.get("unit") != "series_change" or not isinstance(item.get("value"), dict):
            continue
        row = item["value"]
        if item["metric"] == "macro.change.hibor":
            for key, label in (("overnight_change_bps", "overnight_delta"), ("one_month_change_bps", "hibor_delta")):
                bp = finite_number(row.get(key))
                if bp is not None and row.get("end_of_day") and row.get("previous_end_of_day"):
                    lines.append(strings[label].format(
                        day=row["end_of_day"], previous=row["previous_end_of_day"], delta=f"{bp:+.3f}",
                    ))
        elif row.get("series") == "CUUR0000SA0":
            changes = []
            for key in ("mom_pct", "yoy_pct"):
                rate = finite_number(row.get(key))
                if rate is not None:
                    changes.append(strings[key].format(value=f"{rate:+.2f}"))
            if changes and row.get("period"):
                lines.append(strings["cpi_delta"].format(period=row["period"], changes=strings["sep"].join(changes)))
        elif row.get("series") == "CES0000000001":
            delta = finite_number(row.get("mom_change_thousands"))
            if delta is not None and row.get("period"):
                preliminary = any(isinstance(note, dict) and note.get("code") == "P" for note in row.get("footnotes") or [])
                lines.append(strings["payroll_delta"].format(
                    period=row["period"], delta=f"{delta:+,g}", note=strings["preliminary"] if preliminary else "",
                ))
    return lines


def _explain_quote_basis(section, by_ref, strings):
    if missing_narrative(section.get("narrative")):
        return
    quotes = {row["metric"]: row for row in by_ref.values() if row["metric"].startswith("quote.")
              and not row.get("quality_flags")}
    required = ("quote.price", "quote.previousClose", "quote.changePercent")
    price, reference, change = [finite_number(quotes.get(k, {}).get("value")) for k in required]
    if not price or not reference or change is None:
        return
    for ref in section["evidence_refs"]:
        row = by_ref.get(ref, {})
        if row.get("category") != "news":
            continue
        window = (row.get("value") or {}).get("observed_window") or {}
        base, close, delta = [finite_number(window.get(k)) for k in ("base_close", "first_close", "return_pct")]
        if not base or not close or delta is None or window.get("first_session") != quotes["quote.price"]["as_of"][:10]:
            continue
        if abs(close - price) > price * 0.00001 or abs(reference - base) < base * 0.0001:
            continue
        note = strings["quote_basis"].format(day=window["first_session"], quote=f"{reference:.7g}",
                                             base=f"{base:.7g}", change=f"{change:+.2f}", delta=f"{delta:+.2f}")
        section["narrative"] += strings["space"] + note
        section["evidence_refs"] = list(dict.fromkeys(section["evidence_refs"] + [quotes[k]["evidence_id"] for k in required]))
        return


def apply_equity_explanations(dimensions, analysis, observations, language):
    """Require citations for the subject of each optional paragraph as well as any supporting context."""
    strings = evidence_text(language)
    by_ref = {row["evidence_id"]: row for row in observations}
    by_key = {row["key"]: row for row in dimensions}
    _explain_quote_basis(by_key["news_sentiment"], by_ref, strings)
    changes = _comparison_lines(observations, strings)
    for key, field, prefix in (("macro", "macro_analysis", "macro."),
                               ("market_specific", "disclosure_analysis", "disclosure.")):
        section = by_key[key]
        detail = analysis.get(field) or {}
        refs = detail.get("evidence_refs") if isinstance(detail, dict) else None
        cited = [by_ref.get(ref) for ref in refs if isinstance(ref, str)] if isinstance(refs, list) else []
        relevant = [row for row in cited if row and not row.get("quality_flags") and row["metric"].startswith(prefix)]
        if key == "market_specific":
            relevant = [row for row in relevant if row.get("unit") == "document_excerpt"]
        if key == "macro":
            relevant = [row for row in relevant if row.get("unit") == "series_change"]
        text = ""
        if (relevant and all(cited) and len(cited) == len(refs) and not missing_narrative(detail.get("text"))):
            text = detail["text"].strip()
            section["evidence_refs"] = list(dict.fromkeys(section["evidence_refs"] + refs))
            section.setdefault("narrative_code", {})["analysis_refs"] = refs
        if key == "macro" and (changes or text):
            section["narrative"] = strings["space"].join(changes + ([text] if text else []))
            section["narrative_code"]["use_report_text"] = True
        elif key == "market_specific" and text:
            section["narrative"] = text + strings["space"] + section["narrative"]
