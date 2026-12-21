"""Issuer-linked supply and demand evidence. Preserve the quoted subject, not inferred counterparties."""
from __future__ import annotations

import re
from datetime import datetime
from time import monotonic

import requests

from .equity_context import utc

_INPUT = re.compile(
    r"\b(?:suppliers?|sourcing|procurement|subcontractors?|contract manufacturers?|purchases? from|"
    r"manufacturing partners?|raw material costs?|component costs?|foundries|supply constraints?)\b"
    r"|供[应應]商|原材料|[采採][购購]|零部件|代工|上游", re.I)
_OUTPUT = re.compile(
    r"\b(?:(?:largest|top|major|significant|direct|indirect|single|two|three|end) customers?|"
    r"customers? (?:accounted|represented|include)|distribution partners?|distributors?|"
    r"sales to (?!third parties)|customer concentration|orders? from|order backlog|end.market demand|"
    r"provide members of .{2,70} with|provide .{2,55} products? to)\b"
    r"|主要客[户戶]|大客[户戶]|分[销銷]商|[经經][销銷]商|在手[订訂][单單]|下游", re.I)
_LINK = re.compile(
    r"\b(?:supply (?:chain|(?:framework )?agreement|contract|of)|suppl(?:y|ying|ies) .{1,60} to|"
    r"manufacturing agreement|(?<!material )(?<!content )production capacity|chip supply|memory supply)\b|供[应應][链\u93c8]|供[货貨]|"
    r"供[应應].{0,12}[协協][议議]|[产產][业業][链\u93c8]|[产產]能", re.I)
_TERMS = re.compile(r"\d[\d.]*\s*%|\b(?:agreement|contract|accounted|purchases?|revenue|sales|costs?)\b|"
                    r"合[同約]|[协協][议議]|收入|成本", re.I)


def _topic(sentence):
    inputs, outputs = _INPUT.search(sentence), _OUTPUT.search(sentence)
    if inputs and not outputs:
        return "upstream"
    if outputs and not inputs:
        return "downstream"
    if inputs or _LINK.search(sentence):
        return "industry_chain"
    return None


def filing_passages(text):
    """Keep at most two passages per topic even when the MD&A excerpt omits the business section."""
    picks = {}
    for line in re.split(r"(?<=[.!?])\s+|(?<=[。！？])", text):
        line = re.sub(r"^LETTER FROM THE BOARD\s*[–-]\s*\d+\s*[–-]\s*", "", line.strip(), flags=re.I)
        if not 24 <= len(line) <= 850:
            continue
        if re.search(r"\b(?:purpose of this circular|table of contents|definitions in this circular)\b", line, re.I):
            continue
        topic = _topic(line)
        if topic:
            score = len(_TERMS.findall(line)) + 3 * int("%" in line)
            score += 4 * int(bool(re.search(
                r"\b(?:provide members|prepayments?|commitments?|purchase from|supply to|noncancelable)\b", line, re.I)))
            score += 5 * int(bool(re.search(
                r"\b(?:shortages?|constraints?|single source|limited sources?|sole supplier|cost increases?)\b", line, re.I)))
            rows = picks.setdefault(topic, [])
            if not any(line == row[1] for row in rows):
                rows.append((score, line))
                rows.sort(key=lambda r: -r[0])
                del rows[2:]
    return [items[i][1] for i in (0, 1) for items in picks.values() if len(items) > i]


def operating_passages(document, count, text, deadline):
    """Look past the cover and definitions without extending the download or the job deadline."""
    from .disclosure_pdf import prepare_page

    for index in range(count, min(20, len(document.pages))):
        if monotonic() >= deadline or len(text) >= 80000:
            break
        try:
            page = document.pages[index]
            if not prepare_page(page):
                break
            text += " " + " ".join(page.extract_text()[:12000].split())
        except Exception:
            # Optional later pages must not discard an already readable primary excerpt.
            break
    return filing_passages(text)


def hk_supply_notice(batch, today, zone):
    """Check a longer window for supply agreements, separately from the latest results and news."""
    from .equity_collector import _events
    from .filing_text import _hk_excerpt, _hk_id, _hk_notices

    code = batch.symbol.split(".")[0]
    read = batch.sources.read
    with requests.Session() as session:
        stock_id, _ = read("hkex", ("hkex_id", batch.symbol), 86400, lambda: _hk_id(session, code))
        if not stock_id:
            return []
        rows, _ = read("hkex", ("supply", batch.symbol), 86400, lambda: _hk_notices(
            session, code, stock_id, today, title="SUPPLY", days=365))
        for row in _events(rows, utc(), 365, zone=zone):
            if not _topic(row["headline"]):
                continue
            value, _ = read("hkex", ("hkex_pdf", row["event_id"]), 86400,
                            lambda: _hk_excerpt(session, row, monotonic() + 6))
            return [{**row, **(value or {})}]
    return []


def supply_chain(documents, news, zone=None):
    """Coverage is directional subject matter. A news lead cannot establish a contract or an order."""
    seen, rows = set(), []
    for issuer, entries in ((True, documents), (False, news)):
        for doc in entries:
            url = str(doc.get("url") or "")
            stamp = doc.get("filing_date") or doc.get("datetime")
            if not url.startswith("https://") or not isinstance(stamp, str):
                continue
            try:
                published = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except ValueError:
                continue
            if zone and published.tzinfo:
                published = published.astimezone(zone)
            title = doc.get("headline") or doc.get("form") or ""
            passages = doc.get("supply_passages") or filing_passages(doc.get("summary") or "")
            if not passages and _topic(title):
                passages = [title]
            for line in passages:
                topic = _topic(line)
                key = topic, line.casefold()[:100]
                if not topic or key in seen:
                    continue
                seen.add(key)
                basis = "filing" if issuer and line != title else "filing_title" if issuer else "news_lead"
                rows.append({"kind": topic, "basis": basis, "date": published.date().isoformat(), "source": doc.get("source"),
                             "source_url": url, "title": title[:220], "excerpt": line})
    # Retain evidence from different sides of the chain before adding secondary mentions.
    chosen = []
    for key in ("kind", "source_url", "excerpt"):
        for row in rows:
            if len(chosen) < 5 and all(x[key] != row[key] for x in chosen):
                chosen.append(row)
    return chosen
