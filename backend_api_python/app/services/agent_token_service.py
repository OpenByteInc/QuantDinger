"""Shared Agent Token issuance / listing for admin and self-service routes."""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from app.utils.agent_auth import (
    ALL_SCOPES,
    SCOPE_C,
    SCOPE_T,
    ensure_agent_gateway_schema,
    generate_token,
    parse_csv_list,
    parse_scopes,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)

_SAAS_MODE_VALUES = {"saas", "shared", "hosted", "multitenant", "multi-tenant"}
USER_SCOPES = frozenset(s for s in ALL_SCOPES if s != SCOPE_C)

_USER_FUND_RISKS = [
    "Agent instructions can trigger real orders; misconfiguration or prompt injection may cause unintended trades and financial loss.",
    "A leaked token grants API access within its scopes until revoked — treat it like an exchange API key.",
    "Broker orders and strategy starts require a live T token and enabled trading switches. Agent live trading is enabled by default.",
    "Paper-only mode simulates fills and never touches exchange credentials, but still consumes platform compute and job queue capacity.",
]

_SYSTEM_RISKS = [
    "Many concurrent agents increase load on DB connection pools, agent job workers, and background strategy threads.",
    "Burst traffic from automated clients can hit per-token rate limits and exchange API rate limits, affecting other tenants on shared infrastructure.",
    "Audit logs record calls but cannot replace human review of agent behavior or strategy changes.",
    "On multi-tenant SaaS, opening the T (Trading) scope expands platform operational and compliance responsibility for all hosted users.",
]


class TokenIssueError(Exception):
    """Validation failure while minting a token."""

    def __init__(
        self,
        message: str,
        *,
        code: int = 400,
        details: Any = None,
        http: int | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details
        self.http = http if http is not None else code


def is_saas_mode() -> bool:
    raw = (os.environ.get("QUANTDINGER_DEPLOYMENT_MODE") or "").strip().lower()
    return raw in _SAAS_MODE_VALUES


def agent_live_trading_enabled() -> bool:
    raw = os.getenv("AGENT_LIVE_TRADING_ENABLED", "true").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def deployment_mode_label() -> str:
    raw = (os.environ.get("QUANTDINGER_DEPLOYMENT_MODE") or "").strip().lower()
    return raw or "self_hosted"


def _positive_env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def get_token_policy(
    *,
    for_admin: bool = False,
    allow_t_scope: bool = True,
) -> dict[str, Any]:
    saas = is_saas_mode()
    allowed_scopes = set(ALL_SCOPES if for_admin else USER_SCOPES)
    if not allow_t_scope:
        allowed_scopes.discard(SCOPE_T)
    risks = {
        "user_funds": list(_USER_FUND_RISKS),
        "system": list(_SYSTEM_RISKS) if saas else list(_SYSTEM_RISKS[:3]),
    }
    return {
        "deployment_mode": deployment_mode_label(),
        "is_saas": saas,
        "agent_live_trading_enabled": agent_live_trading_enabled(),
        "allowed_scopes": sorted(allowed_scopes),
        "c_scope_admin_only": True,
        "default_paper_only": True,
        "default_max_order_notional": _positive_env_float("AGENT_DEFAULT_MAX_ORDER_NOTIONAL", 1000),
        "default_max_daily_notional": _positive_env_float("AGENT_DEFAULT_MAX_DAILY_NOTIONAL", 5000),
        "live_trading_requires_ack": True,
        "risk_disclosure": risks,
    }


def _normalize_expiry(days: int | None) -> datetime | None:
    if not days:
        return None
    try:
        d = int(days)
    except Exception:
        return None
    if d <= 0:
        return None
    return datetime.now(timezone.utc) + timedelta(days=d)


def _parse_issue_body(
    body: dict[str, Any],
    *,
    allow_c_scope: bool,
    allow_t_scope: bool = True,
) -> dict[str, Any]:
    name = (body.get("name") or "").strip() or f"agent-{int(datetime.utcnow().timestamp())}"
    scopes = parse_scopes(body.get("scopes")) or {"R"}

    if not allow_c_scope:
        if SCOPE_C in scopes:
            raise TokenIssueError(
                "C-scope (credentials) tokens can only be issued by an administrator.",
                code=403,
                http=403,
            )
        scopes = scopes & set(USER_SCOPES)

    if not allow_t_scope and SCOPE_T in scopes:
        raise TokenIssueError(
            "T-scope (trading) tokens require trading access.",
            code=403,
            http=403,
        )

    if not scopes:
        raise TokenIssueError("At least one scope is required.", code=400)
    if not scopes.issubset(set(ALL_SCOPES)):
        raise TokenIssueError(f"Unknown scope in {sorted(scopes)}", code=400)

    markets = parse_csv_list(body.get("markets"), default="*")
    instruments = parse_csv_list(body.get("instruments"), default="*")
    paper_only = body.get("paper_only", True)
    if not isinstance(paper_only, bool):
        raise TokenIssueError("paper_only must be a boolean.", code=400)
    if "T" in scopes and not paper_only:
        if body.get("ack_live_trading_risk") is not True:
            raise TokenIssueError(
                "Issuing a live-eligible T-scope token requires "
                "ack_live_trading_risk=true after reviewing the risk disclosure.",
                code=400,
                details="Set paper_only=true for paper-only trading, or pass "
                "ack_live_trading_risk=true to confirm you accept live-trading risks.",
            )

    rate_limit = int(body.get("rate_limit_per_min") or 60)
    if rate_limit < 1 or rate_limit > 6000:
        raise TokenIssueError("rate_limit_per_min must be between 1 and 6000.", code=400)
    try:
        max_order_notional = float(
            body["max_order_notional"]
            if "max_order_notional" in body
            else _positive_env_float("AGENT_DEFAULT_MAX_ORDER_NOTIONAL", 1000)
        )
        max_daily_notional = float(
            body["max_daily_notional"]
            if "max_daily_notional" in body
            else _positive_env_float("AGENT_DEFAULT_MAX_DAILY_NOTIONAL", 5000)
        )
    except (TypeError, ValueError):
        raise TokenIssueError("Trading notional limits must be numeric.", code=400)
    if (
        not math.isfinite(max_order_notional)
        or not math.isfinite(max_daily_notional)
        or max_order_notional <= 0
        or max_daily_notional <= 0
    ):
        raise TokenIssueError("Trading notional limits must be positive.", code=400)
    if max_daily_notional < max_order_notional:
        raise TokenIssueError("max_daily_notional must be at least max_order_notional.", code=400)
    expires_at = _normalize_expiry(body.get("expires_in_days"))

    return {
        "name": name,
        "scopes": scopes,
        "markets": markets,
        "instruments": instruments,
        "paper_only": paper_only,
        "rate_limit": rate_limit,
        "max_order_notional": max_order_notional,
        "max_daily_notional": max_daily_notional,
        "expires_at": expires_at,
    }


def issue_agent_token(
    user_id: int,
    body: dict[str, Any],
    *,
    allow_c_scope: bool,
    allow_t_scope: bool = True,
) -> dict[str, Any]:
    ensure_agent_gateway_schema()
    parsed = _parse_issue_body(
        body,
        allow_c_scope=allow_c_scope,
        allow_t_scope=allow_t_scope,
    )

    full_token, prefix, token_hash = generate_token()

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            INSERT INTO qd_agent_tokens
              (user_id, name, token_prefix, token_hash, scopes, markets, instruments,
               paper_only, rate_limit_per_min, max_order_notional,
               max_daily_notional, status, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s)
            RETURNING id, created_at
            """,
            (
                int(user_id),
                parsed["name"],
                prefix,
                token_hash,
                ",".join(sorted(parsed["scopes"])),
                ",".join(parsed["markets"]),
                ",".join(parsed["instruments"]),
                parsed["paper_only"],
                parsed["rate_limit"],
                parsed["max_order_notional"],
                parsed["max_daily_notional"],
                parsed["expires_at"],
            ),
        )
        db.commit()
        cur.execute(
            "SELECT id, created_at FROM qd_agent_tokens WHERE token_hash = %s",
            (token_hash,),
        )
        row = cur.fetchone()
        cur.close()

    logger.info(
        "agent token issued user_id=%s token_id=%s scopes=%s paper_only=%s saas=%s",
        int(user_id),
        int(row["id"]),
        [scope for scope in sorted(ALL_SCOPES) if scope in parsed["scopes"]],
        parsed["paper_only"] is True,
        is_saas_mode(),
    )

    return {
        "id": row["id"],
        "name": parsed["name"],
        "token": full_token,
        "token_prefix": prefix,
        "scopes": sorted(parsed["scopes"]),
        "markets": parsed["markets"],
        "instruments": parsed["instruments"],
        "paper_only": parsed["paper_only"],
        "rate_limit_per_min": parsed["rate_limit"],
        "max_order_notional": parsed["max_order_notional"],
        "max_daily_notional": parsed["max_daily_notional"],
        "expires_at": parsed["expires_at"],
        "created_at": row.get("created_at"),
    }


def list_agent_tokens(user_id: int) -> list[dict[str, Any]]:
    ensure_agent_gateway_schema()
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, name, token_prefix, scopes, markets, instruments,
                   paper_only, rate_limit_per_min, max_order_notional,
                   max_daily_notional, status, expires_at,
                   last_used_at, created_at
            FROM qd_agent_tokens
            WHERE user_id = %s
            ORDER BY id DESC
            """,
            (int(user_id),),
        )
        rows = cur.fetchall() or []
        cur.close()
    return rows


def revoke_agent_token(user_id: int, token_id: int) -> bool:
    ensure_agent_gateway_schema()
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "UPDATE qd_agent_tokens SET status = 'revoked' WHERE id = %s AND user_id = %s",
            (token_id, int(user_id)),
        )
        affected = cur.rowcount
        db.commit()
        cur.close()
    return bool(affected)


def list_agent_audit(user_id: int, limit: int = 100) -> list[dict[str, Any]]:
    ensure_agent_gateway_schema()
    lim = max(1, min(int(limit), 500))
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, agent_name, route, method, scope_class, status_code,
                   idempotency_key, duration_ms, created_at
            FROM qd_agent_audit
            WHERE user_id = %s
            ORDER BY id DESC LIMIT %s
            """,
            (int(user_id), lim),
        )
        rows = cur.fetchall() or []
        cur.close()
    return rows


def list_admin_agent_records(
    kind: str, *, page: int = 1, page_size: int | None = 20,
    search: str = "", user_id: int | None = None,
    scope: str = "", status: str = "",
    paper_only: bool | None = None, method: str = "", result: str = "",
) -> dict[str, Any]:
    """Platform-wide metadata for human administrators, never token secrets.

    Keep this separate from the tenant-scoped self-service functions above.
    Route authorization must run before calling this administrative service.
    """
    if kind == "tokens":
        table, name = "qd_agent_tokens", "name"
        columns = """
            r.id, r.user_id, u.username, r.name, r.token_prefix, r.scopes,
            r.markets, r.instruments, r.paper_only, r.rate_limit_per_min,
            r.max_order_notional, r.max_daily_notional,
            CASE WHEN r.status = 'active' AND r.expires_at <= CURRENT_TIMESTAMP
                 THEN 'expired' ELSE r.status END AS status,
            r.expires_at, r.last_used_at, r.created_at
        """
    elif kind == "audit":
        table, name = "qd_agent_audit", "agent_name"
        columns = """
            r.id, r.user_id, u.username, r.agent_token_id, r.agent_name,
            r.route, r.method, r.scope_class, r.status_code,
            r.idempotency_key, r.duration_ms, r.created_at
        """
    else:
        raise ValueError("Unknown agent record kind")

    ensure_agent_gateway_schema()
    page = max(1, int(page))
    if page_size is not None:
        page_size = max(1, min(int(page_size), 500))
    conditions, params = [], []
    if user_id is not None:
        conditions.append("r.user_id = %s")
        params.append(int(user_id))
    search = search.strip()
    if search:
        escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(
            f"(u.username ILIKE %s OR r.{name} ILIKE %s OR CAST(r.user_id AS TEXT) = %s)"
        )
        params.extend([f"%{escaped}%", f"%{escaped}%", search])
        if kind == "audit":
            conditions[-1] = conditions[-1][:-1] + " OR r.route ILIKE %s)"
            params.append(f"%{escaped}%")
    if scope:
        conditions.append("%s = ANY(string_to_array(r.scopes, ','))" if kind == "tokens" else "r.scope_class = %s")
        params.append(scope)
    if kind == "tokens":
        if status:
            conditions.append("(CASE WHEN r.status = 'active' AND r.expires_at <= CURRENT_TIMESTAMP "
                              "THEN 'expired' ELSE r.status END) = %s")
            params.append(status)
        if paper_only is not None:
            conditions.append("r.paper_only = %s")
            params.append(paper_only)
    else:
        if method:
            conditions.append("r.method = %s")
            params.append(method)
        if result == "429":
            conditions.append("r.status_code = %s")
            params.append(429)
        elif result:
            conditions.append("r.status_code >= %s AND r.status_code < %s")
            lower = int(result[0]) * 100
            params.extend([lower, lower + 100])
    source = f"FROM {table} r LEFT JOIN qd_users u ON u.id = r.user_id"
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(f"SELECT COUNT(*) AS total {source}{where}", tuple(params))
            total = int(cur.fetchone()["total"])
            query = f"SELECT {columns} {source}{where} ORDER BY r.id DESC"
            if page_size is not None:
                query += " LIMIT %s OFFSET %s"
                params.extend([page_size, (page - 1) * page_size])
            cur.execute(query, tuple(params))
            items = cur.fetchall() or []
        finally:
            cur.close()
    return {"items": items, "total": total, "page": page, "page_size": page_size or total}


def revoke_admin_agent_token(actor_user_id: int, token_id: int) -> bool:
    """Revoke any owner's token after the route verifies the human admin role."""
    ensure_agent_gateway_schema()
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                "UPDATE qd_agent_tokens SET status = 'revoked' WHERE id = %s RETURNING user_id",
                (int(token_id),),
            )
            row = cur.fetchone()
            db.commit()
        finally:
            cur.close()
    if row:
        logger.info(
            "agent token revoked by admin actor_user_id=%s token_id=%s owner_user_id=%s",
            actor_user_id, token_id, row["user_id"],
        )
    return bool(row)
