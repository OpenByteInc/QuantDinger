"""Token administration.

Issuance is HUMAN-only — these endpoints require a regular admin JWT, not an
agent token, so an agent can never escalate its own privileges or mint new
tokens for itself or for other tenants.

Endpoints:
  POST   /admin/tokens         issue a new token (admin only; may include C scope)
  GET    /admin/tokens         list tokens (admin only)
  DELETE /admin/tokens/{id}    revoke (admin only)
  GET    /admin/audit          audit log (admin only)

Self-service users manage their own tokens at ``/me/tokens`` (see ``me_tokens.py``).
"""
from __future__ import annotations

from app.services.agent_token_service import (
    TokenIssueError,
    is_saas_mode,
    issue_agent_token,
    list_admin_agent_records,
    revoke_admin_agent_token,
)
from app.utils.auth import admin_required, get_current_user_id, login_required
from app.utils.agent_auth import ALL_SCOPES
from flask import jsonify, request

from . import agent_v1_bp
from ._helpers import envelope, error, get_json_or_400

# Re-export for tests that patch ``admin_routes._is_saas_mode``.
_is_saas_mode = is_saas_mode


def _list_records(kind):
    try:
        page = int(request.args.get("page", 1))
        default_size = request.args.get("limit", 100) if kind == "audit" else 20
        page_size = int(request.args.get("page_size", default_size))
        owner = request.args.get("user_id")
        user_id = int(owner) if owner is not None else None
        search = request.args.get("search", "").strip()
        allowed = {"scope": ALL_SCOPES}
        if kind == "tokens":
            allowed.update(status=("active", "revoked", "expired"), paper_only=("true", "false"))
        else:
            allowed.update(method=("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"),
                           result=("2xx", "3xx", "4xx", "5xx", "429"))
        filters = {}
        for key, choices in allowed.items():
            value = request.args.get(key, "")
            if value:
                if value not in choices:
                    raise ValueError
                filters[key] = value
        if "paper_only" in filters:
            filters["paper_only"] = filters["paper_only"] == "true"
        if page < 1 or page_size < 1 or (user_id is not None and user_id < 1) or len(search) > 200:
            raise ValueError
    except (TypeError, ValueError):
        return error(400, "Invalid pagination or Agent filter", http=400)
    page_size = min(page_size, 500)
    if kind == "tokens" and "page" not in request.args and "page_size" not in request.args:
        page_size = None
    result = list_admin_agent_records(
        kind, page=page, page_size=page_size, search=search, user_id=user_id, **filters,
    )
    items = result.pop("items")
    # Preserve the existing data array and add pagination metadata alongside it.
    return jsonify({"code": 0, "message": "ok", "data": items, "pagination": result}), 200


@agent_v1_bp.route("/admin/tokens", methods=["POST"])
@login_required
@admin_required
def issue_token():
    """Issue a new agent token for the calling admin's tenant."""
    body, err = get_json_or_400()
    if err:
        return err

    user_id = int(get_current_user_id() or 1)
    try:
        data = issue_agent_token(user_id, body, allow_c_scope=True)
    except TokenIssueError as exc:
        return error(exc.code, exc.message, details=exc.details, http=exc.http)
    return envelope(data, message="issued")


@agent_v1_bp.route("/admin/tokens", methods=["GET"])
@login_required
@admin_required
def list_tokens():
    return _list_records("tokens")


@agent_v1_bp.route("/admin/tokens/<int:token_id>", methods=["DELETE"])
@login_required
@admin_required
def revoke_token(token_id: int):
    user_id = int(get_current_user_id() or 1)
    if not revoke_admin_agent_token(user_id, token_id):
        return error(404, "Token not found", http=404)
    return envelope({"id": token_id, "status": "revoked"})


@agent_v1_bp.route("/admin/audit", methods=["GET"])
@login_required
@admin_required
def list_audit():
    return _list_records("audit")
