"""Validate user edits independently of broker and strategy records."""
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re
import uuid

CURRENCIES = ("USD", "CNY", "HKD", "EUR", "JPY", "USDT", "GBP", "USDC")
MARKETS = ("USStock", "HKStock", "CNStock", "Crypto", "Forex", "Futures", "Fund", "Other", "Cash")
WALLETS = {"BTC": r"(?:bc1[ac-hj-np-z02-9]{11,71}|[13][a-km-zA-HJ-NP-Z1-9]{25,34})",
           "ETH": r"0x[0-9a-fA-F]{40}"}


class Invalid(ValueError):
    pass


def require(condition, code="invalid"):
    if not condition:
        raise Invalid(code)


def text(value, limit=64):
    require(isinstance(value, str) and len(value) <= limit and not any(ord(c) < 32 for c in value))
    return value.strip()


def number(value, optional=False, *, zero=False):
    if optional and value in ("", None):
        return None
    try:
        n = Decimal(str(value))
    except (ValueError, InvalidOperation):
        raise Invalid("invalid") from None
    require(n.is_finite() and (n >= 0 if zero else n > 0) and n <= 10**15 and n.as_tuple().exponent >= -18)
    return float(n)


def empty():
    return {"accounts": [], "positions": [], "targets": {}, "epoch": 0, "threshold": 30,
            "daily": False, "locale": "en-US", "alerts": False, "legacy": True}


def linked_accounts(book, credentials):
    """Reconcile Account Center bindings without overriding portfolio preferences."""
    available = {row["id"]: row for row in credentials}
    accounts = [a for a in book["accounts"] if a["kind"] != "api" or a["credential"] in available]
    known = {a.get("credential") for a in accounts} | set(book.get("dismissed", []))
    names = {a["name"].casefold() for a in accounts}
    for cid, row in available.items():
        if cid in known or len(accounts) >= 40:
            continue
        base = " ".join((row.get("name") or "").split())[:64] or row["exchange_id"]
        name = base
        suffix = 1
        while name.casefold() in names:
            name = f"{base[:40]} · {cid}-{suffix}"
            suffix += 1
        names.add(name.casefold())
        accounts.append(dict(id=f"api-{cid}", credential=cid, kind="api", name=name,
                             enabled=True, paper=False, group=""))
    return accounts


def get_account(book, key, manual=False):
    for account in book["accounts"]:
        if key == account["id"]:
            require(not manual or account["kind"] == "manual")
            return account
    raise Invalid("account")


def position(data, book):
    require(isinstance(data, dict))
    account = get_account(book, data.get("account"), True)
    market = data.get("market")
    require(market in MARKETS)
    ccy = data.get("currency")
    require(ccy in CURRENCIES)
    symbol = ccy if market == "Cash" else text(data.get("symbol"), 44).upper()
    require(re.fullmatch(r"[A-Z0-9^][A-Z0-9. /_:=+^-]*", symbol))
    if market == "Crypto" and "/" not in symbol:
        symbol += "/" + ccy
    if market == "Crypto":
        require(symbol.endswith("/" + ccy) and symbol.count("/") == 1)
    side = data.get("side", "long")
    require(side in ("long", "short") and (market != "Cash" or side == "long"))
    day = text(data.get("date", ""), 10)
    if day:
        try:
            require(date.fromisoformat(day).isoformat() == day)
        except ValueError:
            raise Invalid("invalid") from None
    number(data.get("price"), True)  # Validate legacy clients without accepting a price override.
    natural = {"HKStock": "HKD", "CNStock": "CNY", "USStock": "USD"}.get(market)
    require(not natural or natural == ccy)
    return dict(account=account["id"], market=market, currency=ccy, symbol=symbol, side=side,
                quantity=number(data.get("quantity")), cost=number(data.get("cost"), True),
                price=None, group=text(data.get("group", "")), sector=text(data.get("sector", "")),
                note=text(data.get("note", ""), 256), date=day)


def identity(row):
    return tuple(row[k] for k in ("account", "market", "symbol", "side", "currency"))


def cash(book, account, currency, delta):
    get_account(book, account, True)
    key = (account, "Cash", currency, "long", currency)
    row = next((p for p in book["positions"] if identity(p) == key), None)
    value = Decimal(str(row["quantity"] if row else 0)) + Decimal(str(delta))
    require(value >= 0, "insufficient")
    if row and value == 0:
        book["positions"].remove(row)
    elif row:
        row["quantity"] = number(value)
    elif value:
        book["positions"].append(dict(position(dict(account=account, market="Cash",
                                                     currency=currency, quantity=value), book), id=uuid.uuid4().hex))


REPORT_TARGETS = {"browser": None, "email": "email", "telegram": "telegram_chat_id",
                  "discord": "discord_webhook", "webhook": "webhook_url", "phone": "phone"}


def report_channels(book, settings):
    if "reportChannels" in book:
        return book["reportChannels"]
    # Keep existing subscriptions on their old destinations until explicitly changed.
    defaults = settings.get("default_channels") or []
    if isinstance(defaults, str):
        defaults = defaults.split(",")
    if not isinstance(defaults, list):
        defaults = []
    return ["browser"] + [c for c in ("email", "telegram", "discord") if c in defaults]


def notifications(book, paper=False):
    source = book.get("paperNotifications", {}) if paper else book
    alerts = source.get("alerts", False)
    return dict(daily=source.get("daily", False), threshold=source.get("threshold", 30),
                alerts=alerts, syncAlerts=source.get("syncAlerts", alerts))


def notification_edit(data, previous, consent):
    require(isinstance(data, dict))
    require(isinstance(data.get("daily"), bool) and isinstance(data.get("alerts"), bool))
    require(not data["daily"] or previous["daily"] or consent is True)
    prefs = notifications(data)
    prefs["threshold"] = number(data.get("threshold"))
    require(isinstance(prefs["syncAlerts"], bool) and 0.01 <= prefs["threshold"] <= 100)
    return prefs


def edit_report_clock(book, data):
    if "reportTime" not in data and "reportTimeZone" not in data:
        return
    clock, zone = data.get("reportTime"), data.get("reportTimeZone")
    require(isinstance(clock, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock))
    require(isinstance(zone, str) and re.fullmatch(r"[A-Za-z0-9_+/-]{1,64}", zone))
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise Invalid("invalid") from None
    book.update(reportTime=clock, reportTimeZone=zone)


def edit(original, data, credentials):
    require(isinstance(data, dict))
    book = deepcopy(original)
    accounts, rows = book["accounts"], book["positions"]
    op, key = data.get("op"), data.get("id")
    event = {"op": op}
    if op == "settings":
        edit_report_clock(book, data)
        if "reportChannels" in data:
            channels = data["reportChannels"]
            require(isinstance(channels, list) and len(channels) <= len(REPORT_TARGETS))
            require(all(isinstance(c, str) and c in REPORT_TARGETS for c in channels))
            book["reportChannels"] = list(dict.fromkeys(channels))
        book.update(notification_edit(data, notifications(book), data.get("consent")))
        if "paperNotifications" in data:
            book["paperNotifications"] = notification_edit(
                data["paperNotifications"], notifications(book, True), data.get("consent"))
        book["locale"] = text(data.get("locale", "en-US"), 12)
        if "reportCurrency" in data:
            require(data["reportCurrency"] in CURRENCIES)
            book["reportCurrency"] = data["reportCurrency"]
    elif op == "targets":
        values = data.get("targets")
        require(isinstance(values, dict) and all(k in MARKETS for k in values))
        targets = {k: number(v, zero=True) for k, v in values.items()}
        require(not targets or abs(sum(targets.values()) - 100) < 1e-6)
        book["paperTargets" if data.get("paper") is True else "targets"] = targets
    elif op == "legacy":
        book["legacy"] = not book["legacy"]
    elif op == "account":
        kind, name = data.get("kind"), text(data.get("name"))
        require(kind in ("manual", "api", "BTC", "ETH") and name)
        require(not any(a["name"].casefold() == name.casefold() for a in accounts), "duplicate")
        account = dict(id=uuid.uuid4().hex, name=name, kind=kind, enabled=True,
                       paper=data.get("paper") is True, group=text(data.get("group", "")))
        if kind == "api":
            cid = data.get("credential")
            require(type(cid) is int and cid in credentials, "account")
            require(not any(a.get("credential") == cid for a in accounts), "duplicate")
            account["credential"] = cid
            if cid in book.get("dismissed", []):
                book["dismissed"].remove(cid)
        elif kind in WALLETS:
            address = text(data.get("address"), 90)
            require(re.fullmatch(WALLETS[kind], address) and data.get("consent") is True)
            require(not any(a.get("address", "").lower() == address.lower() for a in accounts), "duplicate")
            account["address"] = address
        if kind == "api" and data.get("replace"):
            old = get_account(book, data["replace"], True)
            old["enabled"] = False
        accounts.append(account)
        event["name"] = name
    elif op in ("toggle", "removeAccount", "rename"):
        account = get_account(book, key)
        if op == "toggle":
            account["enabled"] = not account["enabled"]
        elif op == "rename":
            name = text(data.get("name"))
            require(name and not any(a != account and a["name"].casefold() == name.casefold() for a in accounts))
            account.update(name=name, group=text(data.get("group", "")))
        else:
            owned = [p for p in rows if p["account"] == key]
            if owned:
                require(account["kind"] == "manual" and data.get("confirmPositions") is True
                        and data.get("positionCount") == len(owned), "notEmpty")
                event.update(removedPositions=owned, count=len(owned))
                rows[:] = [p for p in rows if p["account"] != key]
            accounts.remove(account)
            if account["kind"] == "api":
                book.setdefault("dismissed", []).append(account["credential"])
        event["name"] = account["name"]
    elif op in ("save", "delete", "import"):
        if op in ("save", "import") and "newAccount" in data:
            require(not key and not data.get("account") and isinstance(data.get("paper"), bool))
            name = text(data["newAccount"])
            require(name)
            require(not any(a["name"].casefold() == name.casefold() for a in accounts), "duplicate")
            account = dict(id=uuid.uuid4().hex, name=name, group="", kind="manual",
                           enabled=True, paper=data["paper"])
            accounts.append(account)
            data = dict(data, account=account["id"])
            event["name"] = name
        if key:
            existing = next((p for p in rows if p["id"] == key), None)
            require(existing and op != "import")
            rows.remove(existing)
            event["before"] = existing
        if op != "delete":
            batch = data.get("rows") if op == "import" else [data]
            require(isinstance(batch, list) and 0 < len(batch) <= 200)
            if op == "import" and "newAccount" in data:
                require(all(isinstance(item, dict) and not item.get("account") for item in batch))
                batch = [dict(item, account=data["account"]) for item in batch]
            for raw in batch:
                row = position(raw, book)
                require(not any(identity(p) == identity(row) for p in rows), "duplicate")
                rows.append(dict(row, id=key or uuid.uuid4().hex))
            event["count"] = len(batch)
            if op == "save":
                event["after"] = rows[-1]
        else:
            require(key)
    elif op == "flow":
        action = data.get("action")
        require(action in ("deposit", "withdraw", "transfer", "income", "fee"))
        source = get_account(book, data.get("account"))
        require(source["enabled"])
        event.update(account=source["id"], paper=source["paper"])
        ccy, amount = data.get("currency"), number(data.get("amount"))
        require(ccy in CURRENCIES)
        sign = 1 if action in ("deposit", "income") else -1
        require(source["kind"] == "manual" or action in ("deposit", "withdraw"))
        if source["kind"] == "manual":
            cash(book, source["id"], ccy, sign * amount)
        if action == "transfer":
            dest = get_account(book, data.get("to"), True)
            require(source["kind"] == "manual" and dest != source and dest["enabled"] and dest["paper"] == source["paper"])
            cash(book, dest["id"], ccy, amount)
            event["to"] = dest["name"]
        event.update(name=source["name"], amount=amount, currency=ccy, action=action,
                     flow=amount * sign if action in ("deposit", "withdraw") else 0)
    else:
        raise Invalid("invalid")
    require(len(rows) <= 300 and len(accounts) <= 40, "limit")
    if op not in ("flow", "settings", "targets", "rename"):
        if op in ("save", "import", "delete"):
            owners = {p["account"] for p in (batch if op != "delete" else [])}
            if "before" in event:
                owners.add(event["before"]["account"])
            affected = [get_account(book, owner, True) for owner in owners]
            account = affected[0]
            require(all(a["paper"] == account["paper"] for a in affected))
            event["paper"] = account["paper"]
            if len(affected) == 1:
                event["account"] = account["id"]
        elif op != "legacy":
            event.update(account=account["id"], paper=account["paper"])
        if op == "save" and key and all(existing.get(k) == event["after"].get(k) for k in
                                        ("account", "market", "symbol", "side", "currency", "quantity", "cost")):
            event["metadataOnly"] = True
            return book, event
        previous = book["epoch"]
        book["epoch"] += 1
        if op == "legacy" or account["kind"] == "manual":
            changed = "paperEpoch" if event.get("paper") else "liveEpoch"
            unchanged = "liveEpoch" if event.get("paper") else "paperEpoch"
            book.setdefault(unchanged, previous)
            book[changed] = book["epoch"]
        else:
            book.pop("liveEpoch", None)
            book.pop("paperEpoch", None)
    return book, event
