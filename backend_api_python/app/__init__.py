"""QuantDinger Python API Flask application factory."""
from __future__ import annotations

import json
import math
import os
from datetime import date, datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

try:
    from dotenv import load_dotenv

    _backend_dir = Path(__file__).resolve().parents[1]
    _env_path = os.environ.get("QUANTDINGER_ENV_FILE")
    if _env_path:
        load_dotenv(_env_path, override=False)
    elif _backend_dir.name == "backend_api_python":
        load_dotenv(_backend_dir.parent / ".env", override=False)
    else:
        load_dotenv(_backend_dir / ".env", override=False)
except Exception:
    pass


def _configure_first_start_database(env):
    """Resolve only the local Compose placeholder after the first .env is loaded."""
    if env.get("QD_COMPOSE_INLINE_DB") != "" or not env.get("POSTGRES_PASSWORD"):
        return
    user = env.get("POSTGRES_USER", "quantdinger")
    database = env.get("POSTGRES_DB", "quantdinger")
    url = urlsplit(env.get("DATABASE_URL", ""))
    if (url.scheme == "postgresql" and url.netloc == f"{user}:@postgres:5432"
            and url.username == user and url.password == "" and url.hostname == "postgres"
            and url.path == f"/{database}" and not url.query and not url.fragment):
        password = quote(env["POSTGRES_PASSWORD"], safe="")
        env["DATABASE_URL"] = url._replace(netloc=f"{user}:{password}@postgres:5432").geturl()


# Health probes also load the application outside the container entrypoint.
_configure_first_start_database(os.environ)

from flask import Flask
from flask.json.provider import DefaultJSONProvider
from flask_cors import CORS

from app.startup import (
    get_pending_order_worker as get_pending_order_worker,
    get_trading_executor as get_trading_executor,
    run_startup_hooks,
)
from app.utils.logger import get_logger, setup_logger
from app.utils.timeutil import to_utc_iso


logger = get_logger(__name__)


class SafeJSONProvider(DefaultJSONProvider):
    """JSON provider that normalizes NaN/Inf and datetime values."""

    @staticmethod
    def default(o):
        if isinstance(o, datetime):
            return to_utc_iso(o)
        if isinstance(o, date):
            return o.isoformat()
        return DefaultJSONProvider.default(o)

    def dumps(self, obj, **kwargs):
        kwargs.setdefault("default", self.default)
        return _safe_json_dumps(obj, **kwargs)


def _safe_json_dumps(obj, **kwargs):
    return json.dumps(_sanitize(obj), **kwargs)


def _sanitize(obj):
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, datetime):
        return to_utc_iso(obj)
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


def _configure_cors(app: Flask) -> None:
    origins = [
        o.strip() for o in os.getenv(
            "FRONTEND_URL",
            "http://localhost:8888,http://localhost:8000",
        ).split(",")
        if o.strip()
    ]
    capacitor_origins = [
        "https://localhost",
        "http://localhost",
        "capacitor://localhost",
        "ionic://localhost",
        "https://localhost:*",
        "http://localhost:*",
    ]
    for origin in capacitor_origins:
        if origin not in origins:
            origins.append(origin)

    CORS(app, origins=origins, supports_credentials=False, send_wildcard=False)
    logger.info(f"CORS allowed origins: {origins}")


def _configure_ibkr_asyncio() -> None:
    try:
        from ib_insync import util as ib_util
        ib_util.patchAsyncio()
        logger.info("ib_insync: patchAsyncio enabled for stable IBKR connections")
    except Exception as exc:
        logger.debug(f"ib_insync patchAsyncio skipped (ib_insync not installed?): {exc}")


def _bootstrap_database() -> None:
    try:
        from app.utils.db import get_db_type, init_database
        logger.info(f"Database type: {get_db_type()}")
        init_database()

        from app.runtime.roles import ProcessRole, current_process_role

        if current_process_role() in {ProcessRole.API, ProcessRole.LEGACY}:
            from app.services.user_service import get_user_service

            get_user_service().ensure_admin_exists()

            try:
                from app.services.builtin_indicators import upgrade_builtin_indicator_samples

                upgrade_builtin_indicator_samples()
            except Exception as sample_exc:
                logger.warning(f"Builtin indicator sample upgrade skipped: {sample_exc}")
    except Exception as e:
        logger.warning(f"Database initialization note: {e}")


def create_app(config_name='default', *, register_http_routes: bool = True):
    """Create and configure the Flask application."""
    app = Flask(__name__)
    app.json_provider_class = SafeJSONProvider
    app.json = SafeJSONProvider(app)
    app.config['JSON_AS_ASCII'] = False

    if register_http_routes:
        _configure_cors(app)
    setup_logger()

    if register_http_routes:
        from app.observability import init_http_observability

        init_http_observability(app)

    from app.utils.auth import _configure_jwt_secret_warnings
    _configure_jwt_secret_warnings()

    _configure_ibkr_asyncio()
    _bootstrap_database()

    if register_http_routes:
        from app.routes import register_routes

        register_routes(app)
        from app.services.ai_usage_receipt import init_ai_usage_receipts
        init_ai_usage_receipts(app)
        from app.services.ai_model_selection import init_ai_model_selection
        init_ai_model_selection(app)
    run_startup_hooks(app)

    return app
