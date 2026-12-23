"""Authenticated human portfolio workspace endpoints."""
from flask import g, jsonify, request

from app.utils.auth import login_required
from app.openapi.blueprint import HumanBlueprint
from app.utils.logger import get_logger
from . import storage
from .book import Invalid, require

assets_blp = HumanBlueprint("asset_overview", __name__)
log = get_logger(__name__)


@assets_blp.route('/overview', methods=['GET', 'POST'])
@assets_blp.doc(parameters=[{"in": "query", "name": "journalPaging", "schema": {"type": "string", "enum": ["1"]},
                             "description": "Omit embedded activity and fetch it from /overview/journal."}])
@login_required
def overview():
    uid = int(g.user_id)
    include_events = request.args.get("journalPaging") != "1"
    try:
        if request.method == "GET":
            result = storage.load(uid, include_events=include_events)
        else:
            require((request.content_length or 0) <= 4200000)
            data = request.get_json(silent=True)
            require(isinstance(data, dict))
            op = data.get("op")
            if op == "marks":
                result = storage.refresh_marks(uid, data)
            elif op == "researchQuotes":
                result = storage.research_quotes(uid)
            elif op == "refresh":
                storage.refresh(uid, force=True)
                result = storage.load(uid, include_events=include_events)
            elif op in ("extract", "diagnose"):
                from .insights import diagnose, extract
                require(data.get("consent") is True)
                if op == "extract":
                    result = {"rows": extract(uid, data.get("image"))}
                else:
                    state = storage.load(uid)
                    require(not state["pending"] and state["version"] == data.get("version"), "pending")
                    result = {"text": diagnose(uid, state["snapshot"], data.get("locale"), data.get("goal", ""),
                                               paper=data.get("paper", False))}
            else:
                storage.save(uid, data)
                result = storage.load(uid, include_events=include_events, known_epochs=data.get("knownEpochs"))
        response = jsonify(code=1, data=result, msg="success")
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Invalid as exc:
        return jsonify(code=0, msg=str(exc), data={"reason": str(exc)}), 409 if str(exc) == "conflict" else 400
    except Exception as exc:
        log.warning("Asset overview request failed: %s", type(exc).__name__)
        return jsonify(code=0, msg="portfolioUnavailable", data=None), 503


@assets_blp.route('/overview/journal', methods=['GET'])
@assets_blp.doc(parameters=[
    {"in": "query", "name": "scope", "required": True, "schema": {"type": "string", "enum": ["live", "paper"]}},
    {"in": "query", "name": "before", "schema": {"type": "string", "pattern": "^[1-9][0-9]{0,18}$"},
     "description": "Exclusive nextCursor from the previous page. Omit for the newest 20 entries."}
])
@login_required
def journal():
    """Read the current user's asset activity in descending event order."""
    try:
        result = storage.journal_page(int(g.user_id), request.args.get("scope"), request.args.get("before"))
        response = jsonify(code=1, data=result, msg="success")
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Invalid:
        return jsonify(code=0, msg="invalid", data=None), 400
    except Exception as exc:
        log.warning("Asset journal request failed: %s", type(exc).__name__)
        return jsonify(code=0, msg="portfolioUnavailable", data=None), 503


@assets_blp.route('/overview/fills', methods=['GET'])
@assets_blp.doc(parameters=[
    {"in": "query", "name": "scope", "required": True, "schema": {"type": "string", "enum": ["live", "paper"]}},
    {"in": "query", "name": "account", "required": True, "schema": {"type": "string"},
     "description": "Enabled portfolio account. Recent venue executions only, up to 100 per product."},
])
@login_required
def fills():
    """Read recent executions without posting a cash flow or updating positions."""
    from .executions import recent
    try:
        result = recent(int(g.user_id), request.args.get("scope"), request.args.get("account"))
        response = jsonify(code=1, data=result, msg="success")
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Invalid:
        return jsonify(code=0, msg="invalid", data=None), 400
    except Exception as exc:
        log.warning("Portfolio fills unavailable: %s", type(exc).__name__)
        return jsonify(code=0, msg="portfolioUnavailable", data=None), 503
