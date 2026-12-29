"""Owner-controlled sharing of a strategy deployment, including its history."""
from flask import g, jsonify, request

from app.routes.strategy_blueprint import strategy_blp
from app.services import strategy_share
from app.utils.auth import login_required


def _reply(data, status=200):
    response = jsonify(code=int(status == 200), msg="success" if status == 200 else "runShare.unavailable", data=data)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response, status


@strategy_blp.route("/strategies/<int:sid>/share", methods=["GET", "POST", "PUT", "DELETE"])
@login_required
def manage_run_share(sid):
    """Read settings, issue or rotate a link, update visibility, or revoke."""
    try:
        return _reply(strategy_share.manage(g.user_id, sid, request.method, request.get_json(silent=True)))
    except LookupError:
        return _reply(None, 404)
    except ValueError:
        return _reply(None, 400)


@strategy_blp.route("/public/runs/<token>", methods=["GET"])
def get_shared_run(token):
    """Read the last published, field-filtered snapshot using a share link."""
    data = strategy_share.read_public(token, request.args.get("history"))
    return _reply(data, 200 if data else 404)


@strategy_blp.route("/strategies/<int:sid>/ai-usage", methods=["GET"])
@login_required
def investment_usage(sid):
    """Read private AI decision history or per-call credit receipts for this deployment."""
    from app.services.ai_investment_usage import read_usage

    page = request.args.get("page", "1")
    if not (1 <= len(page) <= 7 and page.isascii() and page.isdecimal() and int(page) > 0):
        return _reply(None, 400)
    view = request.args.get("view", "credits")
    if view not in {"decisions", "credits"}:
        return _reply(None, 400)
    query = request.args.get("q", "").strip()
    action = request.args.get("action", "")
    if (len(query) > 100 or "\x00" in query
            or action not in {"", "hold", "rebalance", "exit", "failed", "discarded", "learning"}
            or (view != "decisions" and (query or action))):
        return _reply(None, 400)
    data = read_usage(int(g.user_id), sid, int(page), view, query=query, action=action)
    return _reply(data, 200 if data is not None else 404)


@strategy_blp.route("/strategies/ai-investment", methods=["POST"])
@login_required
def create_ai_investment():
    """Save a stopped, long-only model-driven deployment."""
    from app.services.ai_investment import save
    from app.utils.language import detect_request_language

    try:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            body["language"] = detect_request_language(request, body)
        return _reply(save(int(g.user_id), body))
    except (ValueError, TypeError, OverflowError) as exc:
        from app.services.openapi_brokers.forthright import _ReadRateLimited

        if isinstance(exc.__cause__, _ReadRateLimited):
            return jsonify(code=0, msg="runTools.brokerBusy", data=None), 429
        return jsonify(code=0, msg="runTools.invalid", data=None), 400
