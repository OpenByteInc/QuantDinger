"""Server-owned allocation template. The model never supplies executable code."""
from __future__ import annotations

import json
import math
import re

from app.services.strategy_v2.instruments import parse_instrument
from app.utils.db_postgres import get_pg_transaction

INTERVALS = {"m15": 900, "h1": 3600, "h4": 14400, "d1": 86400}
FACTORS = ("technical", "fundamental", "events", "macro", "options")
PATTERNS = {
    "USStock": r"[A-Z]{1,8}(?:[.-][A-Z])?",
    "HKStock": r"[0-9]{1,5}(?:\.HK)?",
    "CNStock": r"[0-9]{6}(?:\.(?:SH|SZ|BJ))?",
    "Crypto": r"[A-Z0-9]{2,15}/USDT",
}


def number(value, low, high):
    if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError("invalid_number")
    return value


def validate(body):
    if not isinstance(body, dict):
        raise ValueError
    market, symbols = body.get("market"), body.get("symbols")
    manager = body.get("frequency") == "adaptive"
    pool_id = body.get("poolId")
    if pool_id is not None and (not manager or type(pool_id) is not int or pool_id <= 0 or market == "Crypto"):
        raise ValueError
    if market not in PATTERNS or not isinstance(symbols, list):
        raise ValueError
    if (pool_id and symbols) or (not pool_id and not 1 <= len(symbols) <= (1200 if manager else 10)):
        raise ValueError
    instruments = []
    for symbol in symbols:
        if not isinstance(symbol, str) or not re.fullmatch(PATTERNS[market], symbol):
            raise ValueError
        key = parse_instrument(f"{market}:{symbol}").key
        if key in instruments:
            raise ValueError
        instruments.append(key)
    if (not manager and body.get("frequency") not in INTERVALS) or body.get("mode") not in ("signal", "live"):
        raise ValueError
    if body["mode"] == "live" and (body.get("confirmed") is not True or not body.get("credentialId")):
        raise ValueError
    if not isinstance(body.get("name"), str) or not 1 <= len(body["name"].strip()) <= 80:
        raise ValueError
    preference = body.get("preference", "")
    if not isinstance(preference, str) or len(preference) > 500:
        raise ValueError
    if not isinstance(body.get("model"), str) or not body["model"]:
        raise ValueError
    weights = body.get("weights", dict.fromkeys(FACTORS, 20) if manager else None)
    if not isinstance(weights, dict) or set(weights) != set(FACTORS):
        raise ValueError
    if not sum(number(w, 0, 100) for w in weights.values()):
        raise ValueError
    number(body.get("capital"), 1, 1e12)
    auto = manager and body.get("drawdown") is None
    return dict(**({"pool_id": pool_id} if pool_id else {}), model=body["model"], instruments=instruments, market=market, frequency=body["frequency"],
                drawdown=0 if auto else number(body.get("drawdown"), 0.1, 99), profit=number(body.get("profit", 0), 0, 1000),
                cap=number(body.get("cap", 100 if manager else None), 1, 100),
                min_trade=number(body.get("minTrade", 0), 0, 1e12),
                fee_buffer=number(body.get("feeBuffer", 0), 0, 1e12),
                stop=0 if manager and "stop" not in body else number(body.get("stop"), 0.1, 99),
                take=number(body.get("take", 0), 0, 500 if manager else 1000),
                weights=weights, preference=preference.strip())


def source(config):
    scope = f"pool={config['pool_code']!r}" if config.get("pool_code") else repr(config["instruments"])
    owned = "get_positions()" if config.get("frequency") == "adaptive" else repr(config["instruments"])
    benchmark = ""
    if config.get("pool_code"):
        # Dynamic subscriptions have no fixed instruments from which to infer the account market.
        key = {"USStock": "USStock:SPY", "HKStock": "HKStock:02800.HK", "CNStock": "CNStock:510300.SH"}[config["market"]]
        benchmark = f"\n    context.set_benchmark({key!r})"
    guard = f"""
    equity = float(context.portfolio.total_value)
    g.peak = max(g.peak, float(context.portfolio.starting_cash), equity)
    if g.equity_stop_reason or g.peak <= 0 or equity > g.peak * (1 - {config['drawdown']!r} / 100):
        return
    g.equity_stop_reason = "ai_max_drawdown"
    for symbol in {owned}:
        if get_position(symbol).amount > 0:
            order_target_percent(symbol, 0, reason="ai_max_drawdown")""".strip("\n")
    if config.get("frequency") == "adaptive" and not config["drawdown"]:
        # The independent runtime guard arms the AI limit before any exposure.
        guard = "    pass"
    return f"""
PERSIST_RUNTIME_STATE = True


def initialize(context):
    context.set_universe({scope}){benchmark}
    context.subscribe(frequency="1d")
    g.peak = 0.0
    g.equity_stop_reason = ""
    g.ai_targets = []


def _equity_risk_exit(context):
{guard}


def _release_equity_risk_exit():
    g.equity_stop_reason = ""


def on_price_tick(context, prices):
    targets = g.ai_targets
    g.ai_targets = []
    for row in targets:
        symbol = row["symbol"]
        if symbol in prices and not g.equity_stop_reason:
            order_target_percent(symbol, row["pct"] / 100, reason="ai_allocation",
                                 stop_loss_pct={config['stop'] / 100!r}, take_profit_pct={config['take'] / 100!r},
                                 client_order_id=row["ref"])


def handle_data(context, data):
    pass
""".strip()


def save(uid, body):
    from app.services.copilot_agent.model_context import resolve
    from app.services.script_source import get_script_source_service
    from app.services.strategy_v2.deployment import get_strategy_v2_deployment_service

    cfg = validate(body)
    if cfg["frequency"] == "adaptive":
        from app.services.strategy_v2.service import _universe_matches, strategy_universe_symbol_limit

        limit = strategy_universe_symbol_limit("1d")
        if cfg.get("pool_id"):
            from app.services.universe import get_universe_service

            service = get_universe_service()
            pools = service.list_universes(uid)
            pool = next((p for p in pools if p["id"] == cfg["pool_id"]), None)
            if (not pool or pool["market"] != cfg["market"] or not pool["code"]
                    or next((p["id"] for p in pools if _universe_matches(p, "POOL:" + pool["code"])), None) != pool["id"]):
                raise ValueError
            members = service.resolve_members(uid, pool["id"])
            if not 1 <= len(members) <= limit or any(m["market"] != cfg["market"] for m in members):
                raise ValueError
            cfg.update(pool_code=pool["code"], pool_name=pool["name"])
        elif len(cfg["instruments"]) > limit:
            raise ValueError
    deployment = get_strategy_v2_deployment_service()
    if cfg["market"] == "Crypto":
        from app.services.market_context import default_crypto_exchange_id

        venue = (deployment._credential_exchange(uid, int(body["credentialId"]))
                 if body["mode"] == "live" else default_crypto_exchange_id())
        if not venue:
            raise ValueError
        cfg["instruments"] = [
            parse_instrument(f"Crypto:{symbol}@{venue}:spot").key for symbol in body["symbols"]
        ]
    cfg["channel"] = resolve(cfg["model"])["channel"]["id"]
    from app.utils.language import normalize_language
    cfg["language"] = normalize_language(body.get("language"))
    with get_pg_transaction() as db:
        source_id = get_script_source_service().create_source({
            "user_id": uid, "name": body["name"].strip(), "code": source(cfg), "asset_type": "script",
            "status": "ready",
        }, managed=True)
        sid = deployment.save(user_id=uid, managed=True, payload={
            "sourceId": source_id, "name": body["name"].strip(), "initialCapital": body["capital"],
            "executionMode": body["mode"], "credentialId": body.get("credentialId") if body["mode"] == "live" else None,
            "leverageEnabled": False, "positionSide": "long", "equityStopLossPct": cfg["drawdown"] / 100,
            "equityTakeProfitPct": cfg["profit"] / 100,
        })
        cur = db.cursor()
        cur.execute("""UPDATE qd_strategies_trading SET trading_config=jsonb_set(trading_config::jsonb,
                       '{ai_investment}',%s::jsonb) WHERE id=%s AND user_id=%s AND status='stopped' RETURNING id""",
                    (json.dumps(cfg), sid, uid))
        if not cur.fetchone():
            raise ValueError
        return {"id": sid}
