"""
Register all human-facing API blueprints with flask-smorest.

Legacy handler bodies stay in ``app/routes/*``; this module wires them into
the OpenAPI generator. Agent Gateway remains on ``/api/agent/v1`` with its
own hand-maintained spec (``docs/agent/agent-openapi.json``).
"""
from __future__ import annotations

from flask_smorest import Api

from app.openapi.tags import ALL_TAGS


# url_prefix -> OpenAPI tag (English)
_PREFIX_TAGS: list[tuple[str, str]] = [
    ("/api/policy", "Policy"),
    ("/api/auth", "Auth"),
    ("/api/users", "Users"),
    ("/api/indicator", "Indicator"),
    ("/api/backtest", "Strategy"),
    ("/api/strategy-evolution", "Strategy"),
    ("/api/market", "Market"),
    ("/api/universes", "Universe"),
    ("/api/factors", "Factor"),
    ("/api/market-modules", "Market"),
    ("/api/ai", "AIChat"),
    ("/api/account", "Account"),
    ("/api/strategy-assets", "Strategy"),
    ("/api/strategies", "Strategy"),
    ("/api/public/runs", "Strategy"),
    ("/api/bots", "Strategy"),
    ("/api/credentials", "Credentials"),
    ("/api/dashboard", "Dashboard"),
    ("/api/settings", "Settings"),
    ("/api/portfolio", "Portfolio"),
    ("/api/ibkr", "IBKR"),
    ("/api/alpaca", "Alpaca"),
    ("/api/{broker}", "Account"),
    ("/api/tiger", "Tiger Brokers"),
    ("/api/webull", "Webull"),
    ("/api/forthright", "Forthright"),
    ("/api/global-market", "GlobalMarket"),
    ("/api/community", "Community"),
    ("/api/fast-analysis", "FastAnalysis"),
    ("/api/billing", "Billing"),
    ("/api/quick-trade", "QuickTrade"),
]


def _tag_for_prefix(prefix: str) -> str | None:
    for p, tag in _PREFIX_TAGS:
        if prefix == p or prefix.startswith(p + "/"):
            return tag
    if prefix in ("", "/"):
        return "Health"
    if prefix == "/api":
        return "Strategy"
    return None


def register_human_blueprints(api: Api) -> None:
    """Mount every human web blueprint on the shared smorest Api instance."""
    from app.openapi.routes.health import blp as health_blp
    from app.routes.policy import policy_blp
    from app.routes.auth import auth_blp
    from app.routes.user import user_blp
    from app.routes.kline import kline_blp
    from app.routes.backtest_center import backtest_center_blp
    from app.routes import backtest_review_routes  # noqa: F401
    from app.routes.strategy_evolution import strategy_evolution_blp
    from app.routes.market import market_blp
    from app.routes.universe import universe_blp
    from app.routes.factors import factors_blp
    import app.routes.fundamental_sync  # noqa: F401
    from app.routes.market_modules import market_modules_blp
    from app.routes.ai_chat import ai_chat_blp
    from app.routes.copilot_research import blp as copilot_research_blp
    from app.routes.indicator import indicator_blp
    from app.routes.indicator_signal_alerts import indicator_signal_alerts_blp
    from app.routes.strategy import strategy_blp
    from app.routes.credentials import credentials_blp
    from app.routes.dashboard import dashboard_blp
    from app.routes.settings import settings_blp
    from app.routes import storage_settings  # noqa: F401
    from app.routes.portfolio import portfolio_blp
    from app.services.asset_overview.routes import assets_blp
    from app.routes.ibkr import ibkr_blp
    from app.routes.alpaca import alpaca_blp
    from app.routes.openapi_brokers import openapi_brokers_blp
    from app.routes.global_market import global_market_blp
    from app.routes.community import community_blp
    from app.routes.fast_analysis import fast_analysis_blp
    from app.routes.billing import billing_blp
    from app.routes.quick_trade import quick_trade_blp

    registrations: list[tuple] = [
        (health_blp, ""),
        (policy_blp, "/api/policy"),
        (auth_blp, "/api/auth"),
        (user_blp, "/api/users"),
        (kline_blp, "/api/indicator"),
        (backtest_center_blp, "/api/backtest"),
        (strategy_evolution_blp, "/api/strategy-evolution"),
        (market_blp, "/api/market"),
        (universe_blp, "/api/universes"),
        (factors_blp, "/api/factors"),
        (market_modules_blp, "/api/market-modules"),
        (ai_chat_blp, "/api/ai"),
        (copilot_research_blp, "/api/ai"),
        (indicator_blp, "/api/indicator"),
        (indicator_signal_alerts_blp, "/api/indicator"),
        (strategy_blp, "/api"),
        (credentials_blp, "/api/credentials"),
        (dashboard_blp, "/api/dashboard"),
        (settings_blp, "/api/settings"),
        (portfolio_blp, "/api/portfolio"),
        (assets_blp, "/api/portfolio"),
        (ibkr_blp, "/api/ibkr"),
        (alpaca_blp, "/api/alpaca"),
        (openapi_brokers_blp, "/api"),
        (global_market_blp, "/api/global-market"),
        (community_blp, "/api/community"),
        (fast_analysis_blp, "/api/fast-analysis"),
        (billing_blp, "/api/billing"),
        (quick_trade_blp, "/api/quick-trade"),
    ]

    for blp, prefix in registrations:
        api.register_blueprint(blp, url_prefix=prefix)

    # Ensure tag metadata exists in the spec.
    opts = api.spec.options.setdefault("tags", [])
    existing = {t["name"] for t in opts if isinstance(t, dict) and "name" in t}
    for tag in ALL_TAGS:
        if tag["name"] not in existing:
            opts.append(tag)


_SSE_PATHS = frozenset({
    "/api/indicator/aiGenerate",
})


def _document_advertisements(paths: dict) -> None:
    operations = paths.get("/api/settings/advertisements", {})
    for method in ("get", "put"):
        operation = operations.get(method)
        if operation is None:
            continue
        operation["security"] = [{"HumanJWT": []}]
        operation["responses"].update({
            "401": {"description": "Authentication required"},
            "403": {"description": "Administrator role required"},
        })
        if method == "get":
            operation["summary"] = "Read advertisement configuration (administrators only)"
            continue
        operation["summary"] = "Replace advertisements using optimistic revision checking"
        operation["responses"]["409"] = {"description": "Revision conflict; reload before saving"}
        operation["requestBody"] = {
            "required": True,
            "content": {"application/json": {"schema": {
                "type": "object",
                "required": ["items", "revision"],
                "properties": {
                    "revision": {"type": "integer", "minimum": 0},
                    "items": {
                        "type": "array", "maxItems": 40,
                        "items": {
                            "type": "object",
                            "required": ["id", "name", "image_url", "target_url", "position", "sort_order", "enabled"],
                            "properties": {
                                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                                "name": {"type": "string", "minLength": 1, "maxLength": 80},
                                "image_url": {"type": "string", "format": "uri", "maxLength": 2048},
                                "target_url": {"type": "string", "format": "uri", "maxLength": 2048},
                                "position": {"type": "string", "enum": ["sidebar", "accounts"]},
                                "sort_order": {"type": "integer", "minimum": 0, "maximum": 9999},
                                "enabled": {"type": "boolean"},
                            },
                        },
                    },
                },
            }}},
        }


def enrich_spec(spec_dict: dict) -> dict:
    """Fill missing operationId / summary / tags on exported OpenAPI paths."""
    import re

    paths = spec_dict.get("paths") or {}

    def _camel(name: str) -> str:
        parts = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).replace("_", " ").split()
        if not parts:
            return name
        return parts[0].lower() + "".join(p.title() for p in parts[1:])

    def _title(name: str) -> str:
        s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name).replace("_", " ").strip()
        return s[:1].upper() + s[1:] if s else name

    _http_tail = re.compile(
        r"\.\s*(GET|POST|PUT|PATCH|DELETE)\s+/",
        re.IGNORECASE,
    )

    def _short_summary(raw: str, fallback: str) -> str:
        text = (raw or "").strip()
        if not text:
            return fallback
        first_line = text.split("\n", 1)[0].strip()
        m = _http_tail.search(first_line)
        if m:
            first_line = first_line[: m.start()].strip().rstrip(".")
        if "Body:" in first_line:
            first_line = first_line.split("Body:", 1)[0].strip().rstrip(".")
        if len(first_line) > 80:
            return fallback
        return first_line or fallback

    def _normalize_operation_docs(op: dict) -> None:
        fallback = _title(op.get("operationId") or "")
        raw_summary = (op.get("summary") or "").strip()
        raw_desc = (op.get("description") or "").strip()

        bloated = (
            len(raw_summary) > 80
            or "Body:" in raw_summary
            or _http_tail.search(raw_summary)
            or "\n" in raw_summary
        )

        if bloated:
            op["summary"] = _short_summary(raw_summary, fallback)
            if raw_summary and raw_summary != op["summary"]:
                op["description"] = (
                    f"{raw_desc}\n\n{raw_summary}".strip()
                    if raw_desc and raw_desc not in raw_summary
                    else raw_summary
                )
        elif not raw_summary:
            op["summary"] = fallback
        elif _http_tail.search(raw_summary):
            op["summary"] = _short_summary(raw_summary, fallback)
            tail = raw_summary[len(op["summary"]) :].lstrip(". ")
            if tail:
                op["description"] = f"{raw_desc}\n\n{tail}".strip() if raw_desc else tail

        responses = op.get("responses") or {}
        if isinstance(responses, dict) and "default" in responses:
            responses.pop("default", None)

    for path, item in paths.items():
        tag = None
        path_parameter_names = re.findall(r"\{([^{}]+)\}", path)
        for prefix, t in _PREFIX_TAGS:
            if path.startswith(prefix):
                tag = t
                break
        if path in ("/", "/health", "/api/health"):
            tag = "Health"
        for method, op in item.items():
            if method.startswith("x-") or not isinstance(op, dict):
                continue
            if not op.get("operationId"):
                # Prefer explicit operationId; fall back to path-derived id.
                slug = re.sub(r"[^a-zA-Z0-9]+", "_", path.strip("/")).strip("_")
                op["operationId"] = _camel(f"{method}_{slug}")
            if not op.get("summary"):
                op["summary"] = _title(op["operationId"])
            _normalize_operation_docs(op)
            if path == "/api/public/runs/{token}":
                op.update({"x-visibility": "public", "security": []})
                op["parameters"] = [{
                    "name": "history", "in": "query", "required": False,
                    "description": (
                        "Optional historyId from the same link. Omit to retrieve the full published snapshot. "
                        "If reuseHistory is true, restore the prior trades when present, prepend the prior curve "
                        "without its last point to the returned curve when present, and remove reuseHistory "
                        "before verifying the snapshot digest."
                    ),
                    "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                }]
                op["responses"]["404"] = {"description": "Unknown, expired or revoked link."}
            elif path in {"/api/strategies/{sid}/share", "/api/strategies/ai-investment", "/api/strategies/{sid}/ai-usage"}:
                op.update({"x-visibility": "private", "security": [{"HumanJWT": []}]})
            if path == "/api/strategies/{sid}/ai-usage":
                op["parameters"] = [{"name": "view", "in": "query", "schema": {
                    "type": "string", "enum": ["credits", "decisions"], "default": "credits",
                }}, {"name": "page", "in": "query", "schema": {
                    "type": "integer", "minimum": 1, "maximum": 9999999, "default": 1,
                }}, {"name": "q", "in": "query", "description": "Decision text, symbol or review ID.", "schema": {
                    "type": "string", "maxLength": 100,
                }}, {"name": "action", "in": "query", "description": (
                    "Decision history only. The learning filter returns model reflections, hypothesis reviews, "
                    "memory revisions and style changes."
                ), "schema": {
                    "type": "string", "enum": ["hold", "rebalance", "exit", "failed", "discarded", "learning"],
                }}]
                op["responses"]["404"] = {"description": "No owned AI investment deployment."}
            if tag:
                op["tags"] = [tag]
            if path_parameter_names:
                parameters = op.setdefault("parameters", [])
                documented = {
                    str(parameter.get("name"))
                    for parameter in parameters
                    if isinstance(parameter, dict) and parameter.get("in") == "path"
                }
                for name in path_parameter_names:
                    if name in documented:
                        continue
                    parameters.append(
                        {
                            "name": name,
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer" if name == "id" or name.endswith("_id") else "string"},
                        }
                    )
            responses = op.setdefault("responses", {})
            has_success = any(str(code).startswith(("2", "3")) for code in responses)
            if not has_success:
                if path in _SSE_PATHS:
                    responses["200"] = {
                        "description": "Server-Sent Events stream",
                        "content": {
                            "text/event-stream": {
                                "schema": {"type": "string"},
                            }
                        },
                    }
                else:
                    responses["200"] = {
                        "description": "OK",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/HumanSuccessEnvelope"},
                            }
                        },
                    }
            if "x-visibility" not in op:
                if path == "/metrics":
                    op["x-visibility"] = "internal"
                elif tag in ("Community", "Market", "Indicator", "Backtest", "Policy", "Auth", "GlobalMarket", "FastAnalysis", "Health"):
                    op["x-visibility"] = "public"
                elif tag in ("Credentials", "QuickTrade", "Billing"):
                    op["x-visibility"] = "private"
                else:
                    op["x-visibility"] = "internal"

    _document_advertisements(paths)
    return spec_dict
