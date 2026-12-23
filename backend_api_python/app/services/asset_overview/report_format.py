"""Keep generated content as data. Only template code supplies channel markup."""
import html
import re
from collections import Counter
from datetime import datetime

from .notification_locales import NEWS_COUNT, NEWS_COVERAGE
from .report_schedule import zone


def news_coverage(rows, locale, instruments=()):
    """Show search outcomes independently of which events the writer discusses."""
    if not rows:
        return ""
    title, *labels = NEWS_COVERAGE.get(locale, NEWS_COVERAGE["en-US"])
    groups = {status: [] for status in ("new", "empty", "partial", "failed", "timeout", "unsupported")}
    counts = Counter(row["symbol"] for row in rows)
    names = {(r["market"], r["symbol"]): r["name"] for r in instruments}
    count_format = NEWS_COUNT.get(locale, "{instrument} ({count})")
    for row in rows:
        symbol = row["symbol"]
        name = names.get((row["market"], symbol))
        if counts[symbol] > 1:
            symbol = f'{row["market"]}/{symbol}'
        if len(rows) <= 12 and name and name != row["symbol"] and len(name) <= 16:
            symbol = f"{name} ({symbol})"
        status = row["status"]
        if row["newEvents"]:
            entry = count_format.format(instrument=symbol, count=row["newEvents"])
            groups["new"].append(entry if len(rows) <= 12 else symbol)
        elif status == "complete":
            groups["empty"].append(symbol)
        if status != "complete":
            groups[status].append(symbol)
    parts = []
    for label, symbols in zip(labels, groups.values()):
        if not symbols:
            continue
        listing = ", ".join(symbols[:12])
        if len(symbols) > 12:
            listing += f" … ({len(symbols)})"
        parts.append(f"{label} {listing}")
    return f"[{title}] " + " · ".join(parts)


def sections(body, book):
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    stamp = ""
    if len(lines) > 1:
        _, sep, raw = lines[0].partition(" · ")
        if sep and re.match(r"^\d{4}-\d{2}-\d{2}T", raw):
            try:
                instant = datetime.fromisoformat(raw)
                local = instant.astimezone(zone(book))
                stamp = local.strftime("%Y-%m-%d  %H:%M") + " · " + book.get("reportTimeZone", "UTC")
                lines.pop(0)
            except ValueError:
                pass
    blocks = []
    for line in lines:
        match = re.fullmatch(r"(?:\[([^\]]{1,60})\]|【([^】]{1,60})】)\s*(.*)", line)
        if match:
            blocks.append((match[1] or match[2], match[3]))
        elif blocks and not blocks[-1][1]:
            blocks[-1] = (blocks[-1][0], line)
        else:
            blocks.append(("", line))
    return stamp, blocks


def plain(stamp, blocks):
    paragraphs = [f"{heading}\n{text}" if heading else text for heading, text in blocks]
    return "\n\n".join(filter(None, [stamp, *paragraphs]))


def telegram(title, stamp, blocks):
    parts = [f"<b>{html.escape(title)}</b>"]
    if stamp:
        parts[0] += f"\n<i>{html.escape(stamp)}</i>"
    for i, (heading, text) in enumerate(blocks):
        prefix = f"<b>{html.escape(heading)}</b>\n" if heading else ""
        budget = 3900 - sum(map(len, parts)) - 2 * len(parts) - len(prefix) - 8
        if budget < 1:
            break
        escaped = html.escape(text, quote=False)
        clipped = len(escaped) > budget
        if clipped:
            escaped = re.sub(r"&[^;]*$", "", escaped[:budget]) + "…"
        parts.append(prefix + (f"<b>{escaped}</b>" if i == 0 and not heading else escaped))
        if clipped:
            break
    return "\n\n".join(parts)


def discord(stamp, blocks):
    def literal(value):
        return re.sub(r"([\\*_\x60~|>\[\]])", r"\\\1", value).replace("@", "@\u200b")

    paragraphs = [f"**{literal(h)}**\n{literal(t)}" if h else literal(t) for h, t in blocks]
    return "\n\n".join(filter(None, [stamp, *paragraphs]))[:3800]
