"""Forthright securities preflight, native strategy orders and amendments."""
import re
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal

from app.utils.broker_order_validation import order_number
from .base import BrokerApiError

_INVALID = "brokerAccounts.invalidOrder"
_UNAVAILABLE = "brokerAccounts.forthright.invalidSnapshot"
_TRIGGER = {"slo_trigger_price", "slo_order_price"}
_PROFIT = {"spo_trigger_price", "spo_order_price"}
_ALGO = {"algo_start_time", "algo_end_time", "algo_interval", "algo_max_ratio"}
_GRID = {"market_price", "init_base_price", "ud_type", "grid_up_value", "grid_down_value",
         "buy_type", "sell_type", "up_price", "down_price", "up_qty", "down_qty", "qty"}
_STRATEGIES = {"1": _TRIGGER, "2": _PROFIT, "3": _TRIGGER | _PROFIT, "4": _TRIGGER | _PROFIT,
               "5": {"end_time"}, "6": {"to_type", "trailing_price"}, "7": _ALGO, "8": _ALGO, "9": _GRID}


def _ensure(condition):
    if not condition:
        raise ValueError(_INVALID)


def _date(value):
    try:
        text = str(value)
        _ensure(len(text) == 8 and text.isdigit())
        datetime.strptime(text, "%Y%m%d")
        return int(text)
    except ValueError:
        raise ValueError(_INVALID) from None


def _strategy_fields(kind, fields):
    _ensure(isinstance(kind, str) and kind in _STRATEGIES and isinstance(fields, dict))
    allowed = _STRATEGIES[kind]
    required = allowed - {"algo_max_ratio", "algo_interval"}
    _ensure(required <= fields.keys() <= allowed)
    result = {}
    for key, value in fields.items():
        if key in {"end_time", "algo_start_time", "algo_end_time"}:
            _ensure(isinstance(value, str) and re.fullmatch(r"[0-9: -]{4,19}", value))
        elif key in {"buy_type", "sell_type"}:
            _ensure(value in ("0", "1", "2"))
        elif key in {"to_type", "ud_type"}:
            _ensure(isinstance(value, str) and re.fullmatch(r"\d{1,2}", value))
        elif key == "algo_interval":
            _ensure(type(value) is int and 0 < value <= 2147483647)
        else:
            value = order_number(value, allow_zero=key in ("down_price", "down_qty"))
        result[key] = value
    if kind in ("3", "4"):
        _ensure(result["slo_trigger_price"] < result["spo_trigger_price"])
    if kind == "9":
        _ensure(result["down_price"] < result["init_base_price"] < result["up_price"])
        _ensure(result["down_qty"] < result["up_qty"])
        _ensure(result["ud_type"] != "0" or min(result["grid_up_value"], result["grid_down_value"]) >= .01)
    return result


def stock_parameters(payload, options):
    if options is None:
        return {}
    _ensure(isinstance(options, dict) and options.keys() <= {
        "order_type", "trade_type", "order_valid_type", "order_valid_begindate",
        "order_valid_enddate", "strategy_type", "fields",
    })
    hk = payload["exchange_code"] == "HK"
    code = options.get("order_type", payload["order_type"])
    _ensure(code == payload["order_type"] or (hk and code in (
        ("ELO", "ALO") if payload["order_type"] == "LO" else ("AO",))))
    session = options.get("trade_type", "0")
    _ensure(session in (("0", "2") if hk else ("0", "1", "3")))
    validity = options.get("order_valid_type", "0")
    _ensure(validity in ("0", "1", "2"))
    if session in {"2", "3"} and "strategy_type" not in options:
        _ensure(code == "LO" and validity == "0")
    result = dict(order_type=code, trade_type=session, order_valid_type=validity)
    if validity != "0":
        start, end = (_date(options.get(k)) for k in ("order_valid_begindate", "order_valid_enddate"))
        zone = ZoneInfo("Asia/Hong_Kong" if hk else "America/New_York")
        today = datetime.now(zone).date()
        _ensure(datetime.strptime(str(start), "%Y%m%d").date() == today)
        _ensure(0 <= (datetime.strptime(str(end), "%Y%m%d").date() - today).days <= 90)
        result.update(order_valid_begindate=start, order_valid_enddate=end)
    if "strategy_type" in options:
        kind = options["strategy_type"]
        _ensure(kind != "9" or code in ("MO", "LO"))
        result.update(_strategy_fields(kind, options.get("fields")), strategy_type=kind)
    else:
        _ensure("fields" not in options)
    return result


class ForthrightOrders:
    def _securities(self):
        if self.is_futures:
            raise ValueError("brokerAccounts.forthright.unsupportedMarket")

    def restrictions(self):
        self._securities()
        row = self._query("account_status")
        if not isinstance(row, dict) or str(row.get("trade_account")) != self.account_id:
            raise BrokerApiError(_UNAVAILABLE)
        result = {name: row.get(name) for name in (
            "client_status", "not_allow_buy", "not_allow_sell",
            "risk_assessment_level", "risk_assessment_expiry_date",
        )}
        result["markets"] = [c.strip() for c in str(row.get("en_exchange_code") or "").split(",") if c.strip()]
        result["available"] = True
        return result

    def restriction_summary(self):
        if self.is_futures:
            return None
        try:
            return self.restrictions()
        except Exception:
            return {"available": False}

    def require_allowed(self, payload):
        try:
            status = self.restrictions()
        except ConnectionError as exc:
            raise BrokerApiError("brokerAccounts.forthright.serviceUnavailable") from exc
        sides = ["buy", "sell"] if payload.get("strategy_type") == "9" else [
            "buy" if payload["side"] == "B" else "sell"]
        restrictions = [status["not_allow_" + side] for side in sides]
        if (status["client_status"] != "A" or payload["exchange_code"] not in status["markets"]
                or any(type(flag) is not int or flag != 0 for flag in restrictions)):
            raise BrokerApiError("brokerAccounts.forthright.tradeDenied")
        return status

    def preview(self, *, stock_options=None, **kwargs):
        self._securities()
        payload = self._order_payload(**kwargs)
        payload.update(stock_parameters(payload, stock_options))
        status = self.require_allowed(payload)
        instrument = {k: payload[k] for k in ("exchange_code", "product_code")}
        terms = dict(order_price=payload["order_price"], order_type=payload["order_type"],
                     trade_type=payload.get("trade_type", "0"))
        result = dict(restrictions=status, **instrument, **terms, side=payload["side"],
                      order_qty=payload["order_qty"], maximum=None, fee=None)
        try:
            if payload["side"] == "B":
                capacity = self._query("max_buy", **instrument, **terms)
                maximum = capacity["enable_buy_qty"]
            else:
                maximum = self._query("max_sell", **instrument)["enable_qty"]
            if maximum is not None and maximum != "":
                result["maximum"] = order_number(maximum, allow_zero=True)
        except Exception:
            pass
        try:
            fee = self._query("fee_estimation", **instrument, **terms, side=payload["side"],
                              order_qty=payload["order_qty"])
            if (fee["ccy"] in ("USD", "HKD", "CNY") and fee["commission"] not in (None, "")
                    and fee["market_charge"] not in (None, "")):
                commission = order_number(fee["commission"], allow_zero=True)
                charges = order_number(fee["market_charge"], allow_zero=True)
                result["fee"] = dict(currency=fee["ccy"], commission=commission, market_charge=charges,
                                     total=float(Decimal(str(commission)) + Decimal(str(charges))))
        except Exception:
            pass
        return result

    def strategy_orders(self, filters):
        self._securities()
        query = {}
        for key in ("strategy_relation_id", "en_strategy_type", "en_strategy_stage", "exchange_code"):
            if filters.get(key):
                _ensure(re.fullmatch(r"[A-Za-z0-9_,.-]{1,100}", filters[key]))
                query[key] = filters[key]
        history = filters.get("history") == "1"
        start, end = filters.get("trade_date_from"), filters.get("trade_date_to")
        if start or end:
            _ensure(history and _date(start) <= _date(end))
            query.update(trade_date_from=int(start), trade_date_to=int(end))
        if history:
            query["req_num"] = 100
            if filters.get("position_str"):
                _ensure(len(filters["position_str"]) <= 512)
                query["position_str"] = filters["position_str"]
            pages = [self._query("history_strategy_order", **query)]
        else:
            pages = [self._query("today_strategy_order", algo_flag=i, **query) for i in (0, 1)]
        return [{k: row.get(k) for k in (
            "trade_date", "exchange_code", "strategy_relation_id", "product_code", "order_type",
            "order_qty", "order_price", "side", "strategy_type", "strategy_stage", "position_str",
            "cum_executed_qty", "avg_executed_price", "slo_trigger_price", "spo_trigger_price",
        )} for page in pages if page is not None for row in self._rows(page)]

    def cancel_strategy_order(self, relation, date=None):
        self._securities()
        _ensure(isinstance(relation, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", relation))
        args = {"strategy_relation_id": relation}
        if date is not None:
            args["trade_date"] = _date(date)
        self._trade("cancel_strategy_order", **args)

    def amend_order(self, order_id, quantity, price):
        _ensure(isinstance(order_id, str) and 0 < len(order_id) <= 100)
        row = self._find_order(order_id=order_id, current_only=True)
        order = self._order(row)
        _ensure(order["order_type"] == "limit" and order["status"] in ("submitted", "partially_filled"))
        _ensure(row.get("buySell" if self.is_futures else "side") in ("B", "S"))
        qty = order_number(quantity)
        _ensure(qty > order["filled_qty"])
        _ensure(qty != order_number(order["quantity"]) or order_number(price) != order_number(order["limit_price"]))
        payload = self._order_payload(symbol=order["symbol"], market_type=order["market"],
                                      side=order["side"], quantity=qty, price=price, order_type="limit")
        if self.is_futures:
            _ensure(qty <= order_number(order["quantity"]) and str(row.get("extOrderId")) == order_id
                    and row.get("accOrderNo"))
            data = self._trade("modify_order", external_order_id=order_id, accOrderNo=row["accOrderNo"],
                               **{k: payload[k] for k in ("side", "product_code", "order_qty", "order_price")})
            if not isinstance(data, dict):
                raise ConnectionError("brokerAccounts.forthright.executionUnknown")
            if data.get("returnCode") not in (None, 0):
                raise BrokerApiError(_INVALID)
        else:
            _ensure(str(row.get("order_status")) in ("0", "1", "2", "7"))
            self.require_allowed(payload)
            self._trade("modify_order", order_id=order_id, order_qty=qty, order_price=payload["order_price"])

    def _future_transactions(self, symbol, limit):
        code = str(symbol or "").strip().upper()
        _ensure(not code or re.fullmatch(r"[A-Z0-9._-]{1,32}", code))
        filters = {"product_code": code} if code else {}
        rows = self._pages("done_trade", **self._dates(), **filters, limit=100)
        fills = {}
        for row in rows:
            if code and code != row.get("prodCode"):
                continue
            if (not row.get("prodCode") or row.get("buySell") not in {"B", "S"}
                    or row.get("tradeNo") is None or row.get("recNo") is None or not row.get("extOrderId")):
                raise BrokerApiError(_UNAVAILABLE)
            price = self._number(row.get("avgTradedPrc") or row.get("avgPrice"))
            quantity = self._number(row.get("tradeQty"))
            if price <= 0 or quantity <= 0 or int(quantity) != quantity:
                raise BrokerApiError(_UNAVAILABLE)
            day, clock = row.get("tradeDateStr"), row.get("tradeTimeStr")
            stamp = self._stock_time(row.get("doneTradeDate"), row.get("doneTradeTime"))
            identity = f"{row['extOrderId']}:{row['tradeNo']}:{row['recNo']}"
            fills[identity] = {
                "id": identity, "order_id": str(row["extOrderId"]), "symbol": row["prodCode"],
                "market": "Futures", "side": "buy" if row["buySell"] == "B" else "sell",
                "status": "filled", "filled_qty": int(quantity), "filled_avg_price": price,
                "filled_at": f"{day} {clock}" if day and clock else stamp,
                "fee_status": "pending", "source": "exchange",
            }
        return sorted(fills.values(), key=lambda r: (r["filled_at"] or "", r["id"]),
                      reverse=True)[:max(1, int(limit))]
