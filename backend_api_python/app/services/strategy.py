"""Persistence and lifecycle operations for deployed strategies."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.services.strategy_deletion import (
    StrategyDeleteBlocked, check_snapshot, check_stopped, investment_state, lock_deletion,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.structured_redaction import (
    contains_structured_secret,
    preserve_masked_secrets,
    redact_structured_secrets,
    strip_structured_secrets,
)


logger = get_logger(__name__)
_service: Optional["StrategyService"] = None
MIN_STRATEGY_INVESTMENT_AMOUNT = 10.0
MAX_STRATEGY_INVESTMENT_AMOUNT = 1_000_000.0


class StrategyLimitExceeded(Exception):
    def __init__(self, limit: int, running: int):
        super().__init__("strategyV2.strategyLimitExceeded")
        self.limit = int(limit)
        self.running = int(running)


def _strip_legacy_risk_pct_basis(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_legacy_risk_pct_basis(item)
            for key, item in value.items()
            if key not in {"risk_pct_basis", "riskPctBasis"}
        }
    if isinstance(value, list):
        return [_strip_legacy_risk_pct_basis(item) for item in value]
    return value


def validate_strategy_investment_amount(value: Any) -> float:
    try:
        amount = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("strategyV2.invalidInitialCapital") from exc
    if not MIN_STRATEGY_INVESTMENT_AMOUNT <= amount <= MAX_STRATEGY_INVESTMENT_AMOUNT:
        raise ValueError("strategyV2.invalidInitialCapital")
    return amount


def get_strategy_service() -> "StrategyService":
    global _service
    if _service is None:
        _service = StrategyService()
    return _service


_STRATEGY_SECRET_KEYS = frozenset({
    "spotbrokerid", "futuresbrokerid", "brokerid", "brokercode",
    "channelapicode", "channelcode", "bybitreferer", "brokerreferer",
    "gatechannelid", "htxspotsource",
})


def reject_inline_strategy_secrets(exchange_config: Any) -> None:
    if not isinstance(exchange_config, dict):
        return
    if exchange_config.get("credential_id") or exchange_config.get("credentials_id"):
        return
    if contains_structured_secret(exchange_config, extra_keys=_STRATEGY_SECRET_KEYS):
        raise ValueError("INLINE_STRATEGY_SECRETS_NOT_ALLOWED")


def strip_strategy_secrets(value: Any) -> Any:
    return strip_structured_secrets(value, extra_keys=_STRATEGY_SECRET_KEYS)


def redact_strategy_secrets(value: Any) -> Any:
    return redact_structured_secrets(value, extra_keys=_STRATEGY_SECRET_KEYS)


def redact_strategy_row(row: Dict[str, Any] | None) -> Dict[str, Any] | None:
    if not row:
        return row
    output = dict(row)
    for field in ("exchange_config", "trading_config", "notification_config"):
        if field in output:
            output[field] = redact_strategy_secrets(output[field])
    return output


class StrategyService:
    def get_running_strategies(self) -> List[Dict[str, Any]]:
        return self._query("status = 'running'", ())

    def get_running_strategies_with_type(self) -> List[Dict[str, Any]]:
        return self.get_running_strategies()

    def get_strategy_type(self, strategy_id: int) -> str:
        row = self.get_strategy(strategy_id)
        return str((row or {}).get("strategy_type") or "")

    def update_strategy_status(
        self, strategy_id: int, status: str, user_id: int | None = None, *, expected_deployment: dict | None = None,
    ) -> bool:
        if status not in {"running", "stopped"}:
            raise ValueError("strategyV2.invalidStatus")
        with get_db_connection() as db:
            cur = db.cursor()
            where = "id = ?"
            lookup_values: list[Any] = [int(strategy_id)]
            if user_id is not None:
                where += " AND user_id = ?"
                lookup_values.append(int(user_id))
            if expected_deployment is not None:
                # Recheck the exact revision authorized by the Agent before taking the row lock.
                where += " AND execution_mode = ? AND updated_at = ? AND status = ?"
                lookup_values.extend((
                    expected_deployment["execution_mode"], expected_deployment["updated_at"], "stopped",
                ))
            if status == "stopped":
                cur.execute(
                    f"UPDATE qd_strategies_trading SET status=?, updated_at=NOW() WHERE {where}",
                    (status, *lookup_values),
                )
                changed = int(cur.rowcount or 0)
                db.commit()
                if changed > 0:
                    cur.close()
                    return True
                cur.execute(
                    f"SELECT status FROM qd_strategies_trading WHERE {where}",
                    tuple(lookup_values),
                )
                current = cur.fetchone() or {}
                cur.close()
                return str(current.get("status") or "") == status
            cur.execute(
                f"""
                SELECT id, user_id, status, desired_runtime_epoch, execution_mode, exchange_config
                FROM qd_strategies_trading
                WHERE {where}
                FOR UPDATE
                """,
                tuple(lookup_values),
            )
            strategy = cur.fetchone() or {}
            if not strategy:
                cur.close()
                return False
            if strategy.get("execution_mode") == "live":
                from app.services.strategy_runtime.bindings import lock_account

                config = strategy.get("exchange_config") or {}
                credential = config.get("credential_id") or config.get("credentials_id")
                if (credential and not lock_account(cur, strategy["user_id"], credential)) or (
                    not credential and not config.get("exchange_id")
                ):
                    raise ValueError("strategyV2.credentialRequired")
            current_status = str(strategy.get("status") or "")
            if current_status != "running":
                owner_id = int(strategy["user_id"])
                cur.execute(
                    "SELECT vip_expires_at, vip_plan, vip_is_lifetime FROM qd_users WHERE id=? FOR UPDATE",
                    (owner_id,),
                )
                owner = cur.fetchone() or {}
                limit = max(1, int(float(os.getenv("FREE_USER_STRATEGY_LIMIT", "5") or 5)))
                vip_expires = owner.get("vip_expires_at")
                if isinstance(vip_expires, str) and vip_expires:
                    try:
                        vip_expires = datetime.fromisoformat(vip_expires.replace("Z", "+00:00"))
                    except ValueError:
                        vip_expires = None
                if vip_expires is not None and vip_expires.tzinfo is None:
                    vip_expires = vip_expires.replace(tzinfo=timezone.utc)
                is_vip = bool(owner.get("vip_is_lifetime")) or bool(
                    vip_expires and vip_expires > datetime.now(timezone.utc)
                )
                if is_vip:
                    cur.execute("SELECT strategy_limit FROM qd_billing_plans WHERE code=?", (str(owner.get("vip_plan") or ""),))
                    plan = cur.fetchone() or {}
                    if plan.get("strategy_limit") is not None:
                        limit = max(1, int(plan["strategy_limit"]))
                cur.execute(
                    "SELECT COUNT(*) AS count FROM qd_strategies_trading WHERE user_id=? AND status='running' AND id<>?",
                    (owner_id, int(strategy_id)),
                )
                running = int((cur.fetchone() or {}).get("count") or 0)
                if running >= limit:
                    db.rollback()
                    cur.close()
                    raise StrategyLimitExceeded(limit, running)
            if current_status == "running":
                cur.execute(
                    "UPDATE qd_strategies_trading SET status=?, updated_at=NOW() WHERE id=?",
                    (status, int(strategy_id)),
                )
            else:
                cur.execute(
                    """
                    UPDATE qd_strategies_trading
                    SET status=?,
                        desired_runtime_epoch=GREATEST(COALESCE(desired_runtime_epoch, 0), 0) + 1,
                        runtime_requested_at=NOW(),
                        updated_at=NOW()
                    WHERE id=?
                    """,
                    (status, int(strategy_id)),
                )
            changed = int(cur.rowcount or 0)
            db.commit()
            cur.close()
        return changed > 0

    def request_strategy_runtime_restart(
        self,
        strategy_id: int,
        user_id: int | None = None,
    ) -> bool:
        """Advance the desired runtime generation without changing business state."""
        with get_db_connection() as db:
            cur = db.cursor()
            where = "id = ?"
            values: list[Any] = [int(strategy_id)]
            if user_id is not None:
                where += " AND user_id = ?"
                values.append(int(user_id))
            cur.execute(
                f"SELECT status FROM qd_strategies_trading WHERE {where} FOR UPDATE",
                tuple(values),
            )
            strategy = cur.fetchone() or {}
            if str(strategy.get("status") or "") != "running":
                cur.close()
                return False
            cur.execute(
                f"""
                UPDATE qd_strategies_trading
                SET desired_runtime_epoch=GREATEST(COALESCE(desired_runtime_epoch, 0), 0) + 1,
                    runtime_requested_at=NOW(),
                    updated_at=NOW()
                WHERE {where}
                """,
                tuple(values),
            )
            changed = int(cur.rowcount or 0)
            db.commit()
            cur.close()
        return changed > 0

    def list_strategies(self, user_id: int = 1) -> List[Dict[str, Any]]:
        return self._query("user_id = ?", (int(user_id),))

    def get_strategy(self, strategy_id: int, user_id: int | None = None) -> Optional[Dict[str, Any]]:
        where = "id = ?"
        values: list[Any] = [int(strategy_id)]
        if user_id is not None:
            where += " AND user_id = ?"
            values.append(int(user_id))
        rows = self._query(where, tuple(values))
        return rows[0] if rows else None

    def create_strategy(self, payload: Dict[str, Any]) -> int:
        from app.services.strategy_v2 import get_strategy_v2_deployment_service

        return get_strategy_v2_deployment_service().save(
            user_id=int(payload.get("user_id") or 0),
            payload=self._deployment_payload(payload),
        )

    def update_strategy(self, strategy_id: int, payload: Dict[str, Any], user_id: int | None = None) -> bool:
        existing = self.get_strategy(strategy_id, user_id=user_id)
        if not existing:
            return False
        from app.services.strategy_v2 import get_strategy_v2_deployment_service

        changes = self._deployment_payload(payload)
        existing_config = existing.get("trading_config") or {}
        if existing_config.get("ai_investment"):
            raise ValueError("strategyV2.runtimeConfigInvalid")
        existing_risk = existing_config.get("deployment_risk") or {}
        existing_notifications = existing.get("notification_config") or {}
        existing_targets = existing_notifications.get("targets") or {}
        if isinstance(changes.get("notificationTargets"), dict):
            changes["notificationTargets"] = preserve_masked_secrets(
                changes["notificationTargets"],
                existing_targets,
            )
        merged = {
            "sourceId": existing_config.get("script_source_id"),
            "name": existing.get("strategy_name"),
            "initialCapital": existing.get("initial_capital"),
            "executionMode": existing.get("execution_mode"),
            "leverage": existing.get("leverage"),
            "leverageEnabled": float(existing.get("leverage") or 1) > 1,
            "params": existing_config.get("params") or {},
            "notificationChannels": existing_notifications.get("channels") or [],
            "notificationTargets": existing_targets,
            "directionMode": existing_config.get("direction_mode") or "",
            "positionSide": existing_config.get("position_side") or "",
            "equityTakeProfitPct": existing_risk.get(
                "equity_take_profit_pct",
                existing_config.get("equity_take_profit_pct", 0),
            ),
            "equityStopLossPct": existing_risk.get(
                "equity_stop_loss_pct",
                existing_config.get("equity_stop_loss_pct", 0),
            ),
        }
        merged.update({key: value for key, value in changes.items() if value is not None})
        get_strategy_v2_deployment_service().save(
            user_id=int(existing.get("user_id") or user_id or 0),
            payload=merged,
            strategy_id=int(strategy_id),
        )
        return True

    def patch_trading_config(self, strategy_id: int, patch: Dict[str, Any], user_id: int | None = None) -> bool:
        allowed = {"params", "data_poll_seconds", "risk_tick_seconds", "position_mode", "position_ledger"}
        if set(patch) - allowed:
            raise ValueError("strategyV2.runtimeConfigFieldUnsupported")
        existing = self.get_strategy(strategy_id, user_id=user_id)
        if not existing:
            return False
        config = _strip_legacy_risk_pct_basis(dict(existing.get("trading_config") or {}))
        config.update(patch)
        config = _strip_legacy_risk_pct_basis(config)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "UPDATE qd_strategies_trading SET trading_config = ?, updated_at = NOW() WHERE id = ? AND user_id = ?",
                (json.dumps(config, ensure_ascii=False), int(strategy_id), int(existing["user_id"])),
            )
            changed = int(cur.rowcount or 0)
            db.commit()
            cur.close()
        return changed > 0

    @staticmethod
    def deletion_preview(strategy_id: int, user_id: int, *, lock=False, executing_command=None):
        with get_db_connection() as db:
            cur = db.cursor()
            try:
                if lock:
                    lock_deletion(cur, strategy_id)
                cur.execute(
                    """SELECT id, user_id, status, execution_mode, desired_runtime_epoch, market_category,
                              trading_config->'ai_investment' AS investment
                       FROM qd_strategies_trading WHERE id = %s AND user_id = %s"""
                    + (" FOR UPDATE" if lock else ""), (strategy_id, user_id),
                )
                strategy = cur.fetchone()
                if not strategy or not strategy.get("investment"):
                    return None
                check_stopped(cur, strategy, executing_command=executing_command)
                return investment_state(cur, strategy)
            finally:
                cur.close()

    def verify_deletion_close(self, strategy_id, user_id, snapshot, *, executing_command=None):
        state = self.deletion_preview(strategy_id, user_id, lock=executing_command is None,
                                      executing_command=executing_command)
        if not state or not state["positions"]:
            raise StrategyDeleteBlocked("strategyV2.deleteStateChanged")
        check_snapshot(state, snapshot)

    def queue_deletion_close(self, strategy_id, user_id, snapshot):
        from app.services.strategy_command_repository import StrategyCommandRepository
        from app.utils.db import get_db_transaction

        with get_db_transaction():
            self.verify_deletion_close(strategy_id, user_id, snapshot)
            return StrategyCommandRepository().enqueue(
                strategy_id=strategy_id, user_id=user_id, command_type="stop",
                payload={"close_positions": True, "delete_snapshot": snapshot},
            )

    def delete_strategy(self, strategy_id: int, user_id: int | None = None, *,
                        keep_positions: bool = False, snapshot: str | None = None) -> bool:
        where = "id = ?"
        values: list[Any] = [int(strategy_id)]
        if user_id is not None:
            where += " AND user_id = ?"
            values.append(int(user_id))
        with get_db_connection() as db:
            cur = db.cursor()
            try:
                lock_deletion(cur, int(strategy_id))
                cur.execute(
                    f"""SELECT id, user_id, source_version_id, status, desired_runtime_epoch,
                               execution_mode, market_category, trading_config->'ai_investment' AS investment
                        FROM qd_strategies_trading WHERE {where} FOR UPDATE""",
                    tuple(values),
                )
                strategy = cur.fetchone()
                if not strategy:
                    db.rollback()
                    return False

                check_stopped(cur, strategy)
                if strategy.get("investment"):
                    state = investment_state(cur, strategy)
                    if keep_positions or snapshot is not None:
                        check_snapshot(state, snapshot)
                    if keep_positions and (keep_positions is not True or not user_id or not state["can_keep"]):
                        raise StrategyDeleteBlocked("strategyV2.deleteStateChanged")
                    if state["positions"] and not keep_positions:
                        raise StrategyDeleteBlocked("strategyV2.deleteOpenPositions")
                elif keep_positions or snapshot is not None:
                    raise StrategyDeleteBlocked("strategyV2.deleteStateChanged")

                cur.execute(
                    """
                    UPDATE qd_strategy_commands
                    SET status = 'cancelled',
                        completed_at = COALESCE(completed_at, NOW()),
                        updated_at = NOW(),
                        error_message = CASE
                            WHEN error_message = '' THEN 'strategy_deleted'
                            ELSE error_message
                        END
                    WHERE strategy_id = ?
                      AND (
                        status = 'pending'
                        OR (status = 'processing' AND lease_expires_at < NOW())
                      )
                    """,
                    (int(strategy_id),),
                )
                self._cleanup_strategy_references(cur, int(strategy_id))
                cur.execute(f"DELETE FROM qd_strategies_trading WHERE {where}", tuple(values))
                changed = int(cur.rowcount or 0)
                if changed and strategy.get("investment") and strategy.get("source_version_id"):
                    self._remove_manager_source(cur, strategy)
                db.commit()
            except Exception:
                db.rollback()
                raise
            finally:
                cur.close()
        return changed > 0

    @staticmethod
    def _remove_manager_source(cur, strategy):
        # Only the untouched private template belonging exclusively to this deployment.
        query = """
            DELETE FROM qd_script_sources s USING qd_script_source_versions v
            WHERE v.id = ? AND s.id = v.source_id AND s.user_id = ? AND v.user_id = s.user_id
              AND s.template_key = 'ai_investment' AND v.template_key = s.template_key
              AND s.visibility = 'private' AND s.code = v.code AND s.name = v.name
              AND NOT EXISTS (SELECT 1 FROM qd_script_source_versions newer
                              WHERE newer.source_id = s.id AND newer.version_no > v.version_no)
              AND NOT EXISTS (SELECT 1 FROM qd_strategies_trading t JOIN qd_script_source_versions other
                              ON t.source_version_id = other.id WHERE other.source_id = s.id)
              AND NOT EXISTS (SELECT 1 FROM qd_script_sources copy WHERE copy.source_script_source_id = s.id)
              AND NOT EXISTS (SELECT 1 FROM qd_indicator_codes i WHERE i.source_script_source_id = s.id)
              AND NOT EXISTS (SELECT 1 FROM qd_backtest_runs b WHERE b.source_id = s.id)
        """
        # Only older installations may still have this table. PostgreSQL resolves names at parse time.
        cur.execute("SELECT 1 WHERE to_regclass('qd_portfolio_deployments') IS NOT NULL")
        if cur.fetchone():
            query += " AND NOT EXISTS (SELECT 1 FROM qd_portfolio_deployments p WHERE p.source_id = s.id)"
        cur.execute(query, (strategy["source_version_id"], strategy["user_id"]))

    @staticmethod
    def _cleanup_strategy_references(cur, strategy_id: int) -> None:
        cur.execute(
            """
            UPDATE qd_execution_events AS event
            SET processed_at = COALESCE(event.processed_at, NOW()),
                process_error = 'strategy_deleted',
                next_attempt_at = NOW()
            WHERE event.processed_at IS NULL
              AND EXISTS (
                SELECT 1
                FROM qd_live_order_bindings AS binding
                WHERE binding.strategy_id = ?
                  AND binding.credential_id = event.credential_id
                  AND LOWER(binding.exchange_id) = LOWER(event.exchange_id)
                  AND (
                    (event.exchange_order_id <> '' AND binding.exchange_order_id = event.exchange_order_id)
                    OR (event.client_order_id <> '' AND binding.client_order_id = event.client_order_id)
                  )
              )
            """,
            (strategy_id,),
        )
        cur.execute(
            """
            DELETE FROM pending_orders
            WHERE strategy_id = ?
               OR (NULLIF(payload_json, '')::jsonb ->> 'strategy_id') = ?
            """,
            (strategy_id, str(strategy_id)),
        )
        cur.execute("DELETE FROM qd_live_order_bindings WHERE strategy_id = ?", (strategy_id,))
        cur.execute(
            """
            DELETE FROM strategy_runtime_locks
            WHERE strategy_run_id IN (
                SELECT id FROM strategy_runs WHERE strategy_id = ?
            )
            """,
            (strategy_id,),
        )
        for table in (
            "strategy_order_fills",
            "strategy_order_intents",
            "strategy_runtime_state",
            "strategy_runtime_events",
            "strategy_runs",
            "qd_strategy_commands",
            "qd_strategy_runtime_leases",
        ):
            cur.execute(f"DELETE FROM {table} WHERE strategy_id = ?", (strategy_id,))

        cur.execute("UPDATE qd_backtest_runs SET strategy_id = NULL WHERE strategy_id = ?", (strategy_id,))
        cur.execute("UPDATE qd_backtest_trades SET strategy_id = NULL WHERE strategy_id = ?", (strategy_id,))
        cur.execute("UPDATE qd_indicator_codes SET source_strategy_id = NULL WHERE source_strategy_id = ?", (strategy_id,))

    def batch_start_strategies(self, strategy_ids: List[int], user_id: int | None = None) -> Dict[str, Any]:
        return self._batch_status(strategy_ids, "running", user_id)

    def batch_stop_strategies(self, strategy_ids: List[int], user_id: int | None = None) -> Dict[str, Any]:
        return self._batch_status(strategy_ids, "stopped", user_id)

    def batch_delete_strategies(self, strategy_ids: List[int], user_id: int | None = None) -> Dict[str, Any]:
        deleted: list[int] = []
        failed: list[dict[str, Any]] = []
        for item in strategy_ids:
            strategy_id = int(item)
            try:
                if self.delete_strategy(strategy_id, user_id=user_id):
                    deleted.append(strategy_id)
                else:
                    failed.append({"id": strategy_id, "error": "strategyV2.strategyNotFound"})
            except StrategyDeleteBlocked as exc:
                failed.append({"id": strategy_id, "error": str(exc)})
        return {
            "success": not failed,
            "deleted_ids": deleted,
            "failed_ids": failed,
        }

    def get_exchange_symbols(self, exchange_config: Dict[str, Any], user_id: int = 1) -> Dict[str, Any]:
        from app.services.exchange_execution import resolve_exchange_config
        from app.services.live_trading.factory import create_client

        resolved = resolve_exchange_config(exchange_config, user_id=user_id)
        client = create_client(resolved, market_type=str(resolved.get("market_type") or "swap"), user_id=user_id)
        markets = client.get_markets() if hasattr(client, "get_markets") else []
        return {"success": True, "data": markets}

    def test_exchange_connection(self, exchange_config: Dict[str, Any], user_id: int = 1) -> Dict[str, Any]:
        try:
            from app.services.exchange_execution import resolve_exchange_config
            from app.services.live_trading.factory import create_client

            reject_inline_strategy_secrets(exchange_config)
            resolved = resolve_exchange_config(exchange_config, user_id=user_id)
            client = create_client(resolved, market_type=str(resolved.get("market_type") or "swap"), user_id=user_id)
            data = client.get_account_summary() if hasattr(client, "get_account_summary") else {}
            if not isinstance(data, dict) or data.get("success") is False:
                return {"success": False, "message": "strategyV2.connectionFailed", "data": data}
            return {"success": True, "message": "strategyV2.connectionOk", "data": data}
        except Exception as exc:
            logger.warning('Strategy exchange connection failed (%s)', type(exc).__name__)
            return {"success": False, "message": "strategyV2.connectionFailed", "data": None}

    def _batch_status(self, strategy_ids: List[int], status: str, user_id: int | None) -> Dict[str, Any]:
        success_ids: list[int] = []
        failed_ids: list[dict[str, Any]] = []
        for item in strategy_ids:
            strategy_id = int(item)
            try:
                if self.update_strategy_status(strategy_id, status, user_id=user_id):
                    success_ids.append(strategy_id)
                else:
                    failed_ids.append({"id": strategy_id, "error": "status update affected 0 rows"})
            except Exception as exc:
                failed_ids.append({"id": strategy_id, "error": str(exc)})
        return {
            "success": True,
            "success_ids": success_ids,
            "failed_ids": failed_ids,
            "updated_ids": success_ids,
            "status": status,
        }

    @staticmethod
    def _deployment_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "sourceId", "name", "initialCapital", "executionMode", "credentialId",
            "leverageEnabled", "leverage", "params", "notificationChannels",
            "notificationTargets", "directionMode", "positionSide", "aiDecisionFilter",
            "equityTakeProfitPct", "equityStopLossPct",
        }
        unsupported = set(payload) - allowed - {"user_id"}
        if unsupported:
            raise ValueError("strategyV2.unsupportedFields")
        return {
            key: payload[key]
            for key in allowed
            if key in payload
        }

    @staticmethod
    def _query(where: str, values: tuple[Any, ...]) -> List[Dict[str, Any]]:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(f"SELECT * FROM qd_strategies_trading WHERE {where} ORDER BY id DESC", values)
            rows = cur.fetchall() or []
            cur.close()
        output = []
        for row in rows:
            item = dict(row)
            for field in ("exchange_config", "trading_config", "notification_config"):
                item[field] = _json_object(item.get(field))
            item["trading_config"] = _strip_legacy_risk_pct_basis(item.get("trading_config") or {})
            output.append(item)
        return output


def _json_object(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}
