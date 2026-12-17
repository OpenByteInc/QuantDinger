"""Daily wall-clock schedules. A reservation belongs to a local calendar date."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .book import notifications


def zone(book):
    return ZoneInfo(book["reportTimeZone"]) if book.get("reportTimeZone") else timezone.utc


def local_slot(book, at):
    now = datetime.fromtimestamp(at, zone(book))
    hour, minute = map(int, book.get("reportTime", "00:00").split(":"))
    return now, now.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)


def on_save(before, book, at):
    """An explicit schedule starts at its next occurrence, never retroactively on save."""
    if "reportTime" not in book:
        return
    changed = any(book[k] != before.get(k) for k in ("reportTime", "reportTimeZone"))
    now, slot = local_slot(book, at)
    first = slot.date() + timedelta(days=int(now >= slot))
    for paper, key in ((False, "liveReportFrom"), (True, "paperReportFrom")):
        if notifications(book, paper)["daily"] and (changed or not notifications(before, paper)["daily"]):
            book[key] = first.isoformat()


def due_day(book, at):
    now, slot = local_slot(book, at)
    if now >= slot:
        return now.date().isoformat()
    # A sync at e.g. 23:59 can finish just past midnight.
    yesterday = slot - timedelta(days=1)
    if now - yesterday < timedelta(minutes=15):
        return yesterday.date().isoformat()
    return None


def next_refresh(book, at):
    interval = 300
    if not any(notifications(book, paper)["daily"] for paper in (False, True)):
        return at + interval
    now, slot = local_slot(book, at)
    if now >= slot:
        slot += timedelta(days=1)
    stamp = int(slot.timestamp())
    return stamp if at < stamp < at + interval else at + interval
