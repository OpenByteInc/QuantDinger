"""Durable replay protection for human order submissions across API workers."""

import hashlib
import json
import re
import time
from functools import wraps

from flask import g, jsonify, make_response, request

from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)


def manual_order_idempotency(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        started = time.monotonic()
        key = str(request.headers.get("Idempotency-Key") or "").strip()
        if not key:
            return fn(*args, **kwargs)
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", key):
            return jsonify(success=False, code=0, error="brokerAccounts.invalidOrder"), 400
        scope = (int(g.user_id), request.path, key)
        payload = {"body": request.get_json(silent=True) or {}, "query": request.args.to_dict(flat=False)}
        digest = hashlib.sha256(json.dumps(payload,
                                          sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("""INSERT INTO qd_manual_order_requests
                (user_id, route, request_id, request_hash)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id, route, request_id) DO NOTHING""", (*scope, digest))
            inserted = cur.rowcount > 0
            if not inserted:
                cur.execute("""SELECT request_hash, response_body, response_status
                    FROM qd_manual_order_requests WHERE user_id=%s AND route=%s AND request_id=%s""", scope)
                row = cur.fetchone()
                if row and row["request_hash"] == digest and row["response_status"] is not None:
                    return make_response(row["response_body"], row["response_status"], {"Content-Type": "application/json"})
                message = "manualOrder.pending" if row and row["request_hash"] == digest else "manualOrder.conflict"
                return jsonify(success=False, code=0, error=message, msg=message), 409
            # Never release a reservation after an uncertain outcome or a crash.
            db.commit()
        response = make_response(fn(*args, **kwargs))
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("""UPDATE qd_manual_order_requests SET response_body=%s,
                response_status=%s WHERE user_id=%s AND route=%s AND request_id=%s""",
                (response.get_data(as_text=True), response.status_code, *scope))
            db.commit()
        logger.info("Manual order response route=%s status=%s elapsed_ms=%.1f",
                    request.path, response.status_code, (time.monotonic() - started) * 1000)
        return response
    wrapped._manual_order_idempotency = True
    return wrapped
