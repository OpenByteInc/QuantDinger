"""Persistence boundary for Strategy API V2 deployments."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

from app.utils.flags import parse_flag
from app.services.script_source import AI_INVESTMENT_TEMPLATE, get_script_source_service
from app.services.strategy_v2.entry_review import filter_enabled
from app.services.live_trading.capabilities import (
    supported_crypto_exchange_ids,
    supports_equity_product,
)
from app.services.market.instrument_products import PRODUCT_CRYPTO
from app.services.market.assets import AssetResolutionError, resolve_runtime_instrument
from app.services.settings.capabilities import is_live_trading_enabled
from app.services.strategy_direction import (
    direction_mode_position_side,
    normalize_direction_mode,
)
from app.utils.db import get_db_connection
from app.utils.trading_venue_visibility import is_trading_venue_enabled

from .contract import PLATFORM_MAX_LEVERAGE, StrategyV2ContractError, inspect_strategy_v2


class StrategyDeploymentError(StrategyV2ContractError):
    """Carry only bounded instrument identifiers from the deployment, never provider details."""

    def __init__(self, code: str, *, exchange_id="", symbol="", market_type="", universe=""):
        super().__init__(code)
        self.context = {}
        if isinstance(exchange_id, str) and re.fullmatch(r"[a-z0-9_-]{1,32}", exchange_id):
            self.context["exchange_id"] = exchange_id
        if market_type in ("spot", "swap"):
            self.context["market_type"] = market_type
        if isinstance(symbol, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,63}", symbol):
            self.context["symbol"] = symbol
        if isinstance(universe, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:_-]{0,95}", universe):
            self.context["universe"] = universe

    @classmethod
    def forthright(cls, exc, *, symbol=""):
        key = str(exc)
        if key == "Forthright API error 429":
            key = "brokerAccounts.forthright.serviceUnavailable"
        elif not key.startswith("brokerAccounts."):
            key = "brokerAccounts.snapshotConnectionFailed"
        return cls(key, exchange_id="forthright", symbol=symbol)


class StrategyV2DeploymentService:
    def save(self, *, user_id: int, payload: dict[str, Any], strategy_id: int | None = None,
             managed: bool = False) -> int:
        requested_execution_mode = str(payload.get("executionMode") or "signal").strip().lower()
        if requested_execution_mode == "live" and not is_live_trading_enabled():
            raise StrategyV2ContractError("strategyV2.liveTradingDisabled")
        source_id = int(payload.get("sourceId") or 0)
        source_service = get_script_source_service()
        if not source_id:
            raise StrategyV2ContractError("strategyV2.sourceNotFound")
        if managed:
            source = source_service.get_source(source_id, user_id=user_id, managed=True)
        else:
            source = source_service.get_source(source_id, user_id=user_id)
        if not source:
            raise StrategyV2ContractError("strategyV2.sourceNotFound")
        source_version = source_service.get_latest_version(source_id, user_id=user_id)
        if not source_version:
            raise StrategyV2ContractError("strategyV2.sourceVersionRequired")
        if (source_version.get("template_key") == AI_INVESTMENT_TEMPLATE) != managed:
            raise StrategyV2ContractError("strategyV2.sourceNotFound")
        source_version_id = int(source_version.get("id") or 0)
        source = {
            **source,
            **source_version,
            "id": source_id,
            "source_version_id": source_version_id,
        }
        program = inspect_strategy_v2(str(source.get("code") or ""))
        manifest = program.manifest
        source_metadata = self._object(source.get("metadata"))
        adaptation = self._object(source_metadata.get("marketplace_adaptation"))
        if adaptation.get("requires_backtest") and not self._has_current_version_backtest(
            user_id=int(user_id),
            source_id=source_id,
            code_hash=str(manifest.code_hash or ""),
        ):
            raise StrategyV2ContractError("strategyV2.backtestRequiredForAdaptedStrategy")
        name = str(payload.get("name") or source.get("name") or "").strip()
        if not name:
            raise StrategyV2ContractError("strategyV2.nameRequired")
        initial_capital = float(payload.get("initialCapital") or 0)
        if initial_capital <= 0:
            raise StrategyV2ContractError("strategyV2.invalidInitialCapital")

        risk_supplied = any(
            key in payload
            for key in ("equityTakeProfitPct", "equityStopLossPct")
        )
        try:
            equity_take_profit_pct = float(payload.get("equityTakeProfitPct") or 0)
            equity_stop_loss_pct = float(payload.get("equityStopLossPct") or 0)
        except (TypeError, ValueError) as exc:
            raise StrategyV2ContractError("strategyV2.invalidEquityRiskLimit") from exc
        if not 0 <= equity_stop_loss_pct <= 1 or not 0 <= equity_take_profit_pct <= 10:
            raise StrategyV2ContractError("strategyV2.invalidEquityRiskLimit")

        execution_mode = requested_execution_mode
        if execution_mode not in {"signal", "live"}:
            raise StrategyV2ContractError("strategyV2.invalidExecutionMode")
        credential_id = int(payload.get("credentialId") or 0)
        exchange_id = self._credential_exchange(user_id, credential_id) if execution_mode == "live" else ""
        if execution_mode == "live" and not exchange_id:
            raise StrategyV2ContractError("strategyV2.credentialRequired")
        self._validate_execution_account(manifest.markets, exchange_id, execution_mode)
        live_instruments = self._resolve_live_instruments(
            user_id=user_id,
            manifest=manifest,
            execution_mode=execution_mode,
            exchange_id=exchange_id,
        )
        instrument_products = self._validate_manifest_products(
            manifest.metadata(), exchange_id, execution_mode,
            instruments=live_instruments,
        )
        gate_stock = next((
            item for item in instrument_products
            if item.get("exchange_id") == "gate" and item.get("api_family") == "stock"
        ), None)
        if execution_mode == "live" and gate_stock:
            from app.services.exchange_execution import resolve_exchange_config
            from app.services.market.product_catalog import validate_product_account_environment

            account_config = resolve_exchange_config(
                {"credential_id": credential_id, "exchange_id": exchange_id},
                user_id=user_id,
            )
            try:
                validate_product_account_environment(instrument_products, account_config)
            except ValueError as exc:
                raise StrategyDeploymentError(
                    str(exc), exchange_id=exchange_id, symbol=gate_stock["symbol"], market_type=gate_stock["market_type"],
                ) from exc
        quote_currency = self._validate_live_quote_currency(
            markets=manifest.markets,
            instruments=live_instruments or (
                (manifest.metadata().get("universe") or {}).get("instruments") or []
            ),
            products=instrument_products,
            execution_mode=execution_mode,
        )

        unavailable_lot_symbols = []
        if execution_mode == "live" and exchange_id == "forthright":
            from app.services.exchange_execution import resolve_exchange_config
            from app.services.live_trading.factory import create_client

            account_config = resolve_exchange_config(
                {"credential_id": credential_id, "exchange_id": exchange_id}, user_id=user_id,
            )
            client = None
            try:
                client = create_client(account_config)
                instruments = live_instruments if live_instruments is not None else (
                    manifest.metadata().get("universe") or {}
                ).get("instruments", [])
                unavailable_lot_symbols = self._validate_broker_instruments(client, instruments)
                if manifest.markets == ("Futures",):
                    quote_currency = account_config.get("currency", "USD")
            except StrategyDeploymentError:
                raise
            except (ValueError, RuntimeError, ConnectionError) as exc:
                if not str(exc).startswith("brokerAccounts."):
                    stage = "instruments" if client is not None else "membership"
                    logging.getLogger(__name__).warning(
                        "Forthright deployment preflight failed: stage=%s error=%s",
                        stage, type(exc).__name__,
                    )
                raise StrategyDeploymentError.forthright(exc) from exc
            finally:
                if client is not None:
                    client.disconnect()

        leverage_enabled = parse_flag(payload.get("leverageEnabled"))
        leverage = float(payload.get("leverage") or 1) if leverage_enabled else 1.0
        if leverage_enabled and not self._supports_contract_leverage(manifest.metadata()):
            raise StrategyV2ContractError("strategyV2.leverageCryptoSwapOnly")
        if leverage_enabled and not manifest.leverage_allowed:
            raise StrategyV2ContractError("strategyV2.leverageNotAllowed")
        if leverage_enabled and leverage > min(PLATFORM_MAX_LEVERAGE, manifest.max_leverage):
            raise StrategyV2ContractError("strategyV2.leverageExceedsStrategyLimit")
        leverage = max(1.0, leverage)
        declared_payload_direction = payload.get("directionMode") or payload.get("direction_mode") or ""
        requested_direction = declared_payload_direction or (
            payload.get("positionSide") or payload.get("position_side") or ""
        )
        requested_direction_mode = normalize_direction_mode(requested_direction)
        if str(requested_direction or "").strip() and not requested_direction_mode:
            raise StrategyV2ContractError("strategyV2.directionModeInvalid")
        if (
            manifest.direction_mode
            and str(declared_payload_direction or "").strip()
            and requested_direction_mode
            and requested_direction_mode != manifest.direction_mode
        ):
            raise StrategyV2ContractError("strategyV2.directionModeMismatch")
        direction_mode = manifest.direction_mode or requested_direction_mode
        manifest_market_type = self._manifest_market_type(manifest.metadata())
        if execution_mode == "live" and (manifest_market_type == "swap" or "Futures" in manifest.markets) and not direction_mode:
            raise StrategyV2ContractError("strategyV2.directionModeRequired")
        position_side = direction_mode_position_side(direction_mode)
        notification_config = {
            "channels": list(payload.get("notificationChannels") or []),
            "targets": payload.get("notificationTargets") or {},
        }
        source_runtime = self._object(source_metadata.get("last_run_config"))
        # Sources generated by older robot builders only stored the executor
        # contract at the metadata root.  Recover it so an existing grid does
        # not silently fall back to the generic Strategy V2 bar loop after it
        # is edited or redeployed.
        legacy_executor_type = str(source_metadata.get("executor_type") or "").strip().lower()
        legacy_executor_config = self._object(source_metadata.get("executor_config"))
        if legacy_executor_type in {
            "grid",
            "dca",
            "martingale",
            "layered_martingale",
        }:
            legacy_runtime = {
                "strategy_family": "robot",
                "executor_type": legacy_executor_type,
                "executor_config": legacy_executor_config,
                "executor_preview": self._object(source_metadata.get("executor_preview")),
                "entry_trigger_mode": (
                    "exchange_resting_orders"
                    if legacy_executor_type == "grid"
                    else "realtime_price"
                    if legacy_executor_type in {"martingale", "layered_martingale"}
                    else "schedule"
                ),
            }
            if legacy_executor_type == "grid":
                count = max(2, int(legacy_executor_config.get("grid_count") or 2))
                total_amount = max(
                    0.0,
                    float(legacy_executor_config.get("total_amount_quote") or 0.0),
                )
                direction = str(legacy_executor_config.get("side") or "long").strip().lower()
                legacy_runtime.update({
                    "bot_type": "grid",
                    "bot_params": {
                        "upperPrice": float(legacy_executor_config.get("end_price") or 0.0),
                        "lowerPrice": float(legacy_executor_config.get("start_price") or 0.0),
                        "gridCount": count,
                        "gridCountUnit": "cells",
                        "amountPerGrid": total_amount / count,
                        "amountPerGridPct": 1.0 / count,
                        "gridMode": str(legacy_executor_config.get("grid_mode") or "arithmetic"),
                        "gridDirection": direction,
                        "initialPositionPct": (
                            0.0
                            if direction == "neutral"
                            else float(legacy_executor_config.get("initial_position_pct") or 0.0)
                        ),
                        "orderMode": "maker",
                        "boundaryAction": "pause",
                        "maxOpenOrders": int(legacy_executor_config.get("max_open_orders") or 4),
                        "minSpreadBetweenOrders": float(
                            legacy_executor_config.get("min_spread_between_orders") or 0.0
                        ),
                        "orderFrequency": int(legacy_executor_config.get("order_frequency") or 0),
                        "dynamicAnchor": parse_flag(legacy_executor_config.get("dynamic_anchor")),
                    },
                })
            source_runtime = {**legacy_runtime, **source_runtime}
        if source_runtime.get("executor_type") == "layered_martingale":
            plan = self._object(source_runtime.get("executor_config"))
            if "first_order_amount" in plan and initial_capital < float(plan.get("planned_capital") or 0):
                raise StrategyV2ContractError("strategyV2.invalidInitialCapital")
        generated_runtime = payload.get("strategyRuntimeConfig") or payload.get("strategy_runtime_config") or {}
        if not isinstance(generated_runtime, dict):
            raise StrategyV2ContractError("strategyV2.runtimeConfigInvalid")
        allowed_runtime_keys = {
            "strategy_family",
            "executor_type",
            "executor_config",
            "executor_preview",
            "bot_type",
            "bot_params",
            "symbol",
            "market_type",
            "margin_mode",
            "stop_loss_pct",
            "take_profit_pct",
            "entry_trigger_mode",
            "risk_tick_seconds",
            "price_stale_after_seconds",
            "equity_take_profit_pct",
            "equity_stop_loss_pct",
            "equity_trailing_enabled",
            "equity_trailing_activation_pct",
            "equity_trailing_callback_pct",
        }
        # A visual robot is saved as a normal Strategy API V2 source before the
        # live wizard opens.  The wizard only sends the source id and runtime
        # account settings, so recover the whitelisted robot/executor contract
        # from the source metadata.  Without this merge a grid source silently
        # falls back to the generic bar-driven script runtime instead of the
        # durable resting-order GridEngine.
        runtime_config = {
            key: value
            for key, value in source_runtime.items()
            if key in allowed_runtime_keys
        }
        runtime_config.update({
            key: value
            for key, value in generated_runtime.items()
            if key in allowed_runtime_keys
        })
        manifest_metadata = manifest.metadata()
        manifest_market_type = self._manifest_market_type(manifest_metadata)
        symbol = self._manifest_symbol(manifest_metadata)
        declared_family = str(
            self._object(manifest_metadata.get("metadata")).get("strategy_family") or ""
        ).strip().lower().replace("-", "_")
        if declared_family and declared_family not in {
            "robot",
            "grid",
            "dca",
            "martingale",
            "layered_martingale",
        }:
            for stale_key in (
                "executor_type",
                "executor_config",
                "executor_preview",
                "bot_type",
                "bot_params",
            ):
                runtime_config.pop(stale_key, None)
            runtime_config["strategy_family"] = declared_family
        # Source metadata also contains the IDE's last run configuration.  That
        # configuration may still carry the editor defaults (Crypto/BTC/USDT)
        # even when the compiled source contract declares another instrument
        # such as USStock:SPY.  A deployment must always follow the immutable
        # compiled contract; otherwise the UI and parts of the runtime can
        # observe different instruments for the same strategy.
        runtime_config["symbol"] = symbol
        runtime_config["market_type"] = manifest_market_type
        # Older visual-builder sources persisted executor_type but omitted
        # bot_type. Canonicalize it before grid budget/ledger setup so a grid
        # can never silently deploy as a generic bar-driven strategy.
        from app.services.strategy_runtime.bot_type import resolve_bot_type

        resolved_bot_type = resolve_bot_type(source, runtime_config)
        if resolved_bot_type:
            runtime_config["bot_type"] = resolved_bot_type
        self._validate_bot_product_compatibility(
            bot_type=str(runtime_config.get("bot_type") or ""),
            instrument_products=instrument_products,
        )
        self._normalize_grid_runtime_budget(runtime_config)
        if str(runtime_config.get("bot_type") or "").strip().lower() == "grid":
            runtime_config["position_ledger"] = "fills"
        if risk_supplied:
            runtime_config.update({
                "equity_take_profit_pct": equity_take_profit_pct,
                "equity_stop_loss_pct": equity_stop_loss_pct,
                "deployment_risk": {
                    "basis": "initial_capital",
                    "action": "close_and_stop",
                    "equity_take_profit_pct": equity_take_profit_pct,
                    "equity_stop_loss_pct": equity_stop_loss_pct,
                },
            })
        runtime_config.update({
            "api_version": 2,
            "script_source_id": source_id,
            "script_source_version_id": source_version_id,
            "strategy_manifest": manifest_metadata,
            "initial_capital": initial_capital,
            "leverage_enabled": leverage_enabled,
            "leverage": leverage,
            "params": dict(payload.get("params") or {}),
            "credential_id": credential_id or None,
            "exchange_id": exchange_id,
            "direction_mode": direction_mode,
            "position_side": position_side,
            "instrument_products": instrument_products,
            "quote_currency": quote_currency,
            "ai_decision_filter": filter_enabled(payload.get("aiDecisionFilter")),
        })
        market_category = manifest.markets[0] if len(manifest.markets) == 1 else "Mixed"
        exchange_config = {"credential_id": credential_id, "exchange_id": exchange_id} if credential_id else {}

        with get_db_connection() as db:
            cur = db.cursor()
            values = (
                name,
                market_category,
                execution_mode,
                json.dumps(notification_config, ensure_ascii=False),
                symbol,
                manifest.driving_frequency,
                initial_capital,
                int(leverage),
                manifest_market_type,
                json.dumps(exchange_config, ensure_ascii=False),
                json.dumps(runtime_config, ensure_ascii=False),
                source_version_id,
            )
            if strategy_id:
                from app.services.strategy_runtime.bindings import account_in_use

                cur.execute("SELECT exchange_config, execution_mode FROM qd_strategies_trading "
                            "WHERE id = %s AND user_id = %s FOR UPDATE", (int(strategy_id), int(user_id)))
                previous = cur.fetchone() or {}
                config = previous.get("exchange_config") or {}
                old_id = int(config.get("credential_id") or config.get("credentials_id") or 0)
                if (previous.get("execution_mode") == "live" and
                        (execution_mode != "live" or old_id != credential_id) and
                        account_in_use(cur, user_id, old_id, strategy_id=int(strategy_id))):
                    raise StrategyV2ContractError("runTools.accountInUse")
                cur.execute(
                    """
                    UPDATE qd_strategies_trading
                    SET strategy_name = ?, market_category = ?, execution_mode = ?, notification_config = ?,
                        symbol = ?, timeframe = ?, initial_capital = ?, leverage = ?, market_type = ?,
                        exchange_config = ?, trading_config = ?, source_version_id = ?, strategy_type = 'StrategyV2',
                        updated_at = NOW()
                    WHERE id = ? AND user_id = ?
                    """,
                    (*values, int(strategy_id), int(user_id)),
                )
                if not cur.rowcount:
                    raise StrategyV2ContractError("strategyV2.strategyNotFound")
                deployment_id = int(strategy_id)
            else:
                cur.execute(
                    """
                    INSERT INTO qd_strategies_trading
                      (user_id, strategy_name, strategy_type, market_category, execution_mode,
                       notification_config, status, symbol, timeframe, initial_capital, leverage,
                       market_type, exchange_config, trading_config, source_version_id, created_at, updated_at)
                    VALUES (?, ?, 'StrategyV2', ?, ?, ?, 'stopped', ?, ?, ?, ?, ?, ?, ?, ?, NOW(), NOW())
                    """,
                    (int(user_id), *values),
                )
                deployment_id = int(cur.lastrowid or 0)
            db.commit()
            cur.close()
        if unavailable_lot_symbols:
            from app.utils.strategy_runtime_logs import append_strategy_log

            append_strategy_log(
                deployment_id, "warning",
                "brokerAccounts.forthright.lotUnavailable:"
                f"symbols={','.join(unavailable_lot_symbols)}",
            )
        return deployment_id

    @staticmethod
    def _validate_broker_instruments(client, instruments):
        unavailable = []
        for instrument in instruments:
            try:
                client.validate_instrument(instrument["symbol"], instrument["market"])
            except (ValueError, RuntimeError, ConnectionError) as exc:
                if (isinstance(exc, ValueError) and len(instruments) > 1 and instrument["market"] == "HKStock"
                        and str(exc) == "brokerAccounts.forthright.lotUnavailable"):
                    unavailable.append(instrument["symbol"])
                    continue
                raise StrategyDeploymentError.forthright(exc, symbol=instrument["symbol"]) from exc
        if unavailable and len(unavailable) == len(instruments):
            raise StrategyDeploymentError(
                "brokerAccounts.forthright.lotUnavailable", exchange_id="forthright", symbol=unavailable[0],
            )
        return unavailable

    @staticmethod
    def _object(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, str) and value.strip():
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError, json.JSONDecodeError):
                return {}
            return dict(parsed) if isinstance(parsed, dict) else {}
        return {}

    @classmethod
    def _normalize_grid_runtime_budget(cls, runtime_config: dict[str, Any]) -> None:
        if str(runtime_config.get("bot_type") or "").strip().lower() != "grid":
            return
        bot_params = cls._object(runtime_config.get("bot_params"))
        executor_config = cls._object(runtime_config.get("executor_config"))
        try:
            count = max(
                1,
                int(
                    bot_params.get("gridCount")
                    or bot_params.get("grid_count")
                    or executor_config.get("grid_count")
                    or 1
                ),
            )
        except (TypeError, ValueError):
            count = 1
        if not (
            bot_params.get("amountPerGridPct")
            or bot_params.get("amount_per_grid_pct")
        ):
            bot_params["amountPerGridPct"] = 1.0 / float(count)
        runtime_config["bot_params"] = bot_params

    @staticmethod
    def _credential_exchange(user_id: int, credential_id: int) -> str:
        if not credential_id:
            return ""
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                "SELECT exchange_id FROM qd_exchange_credentials WHERE id = ? AND user_id = ?",
                (credential_id, int(user_id)),
            )
            row = cur.fetchone() or {}
            cur.close()
        return str(row.get("exchange_id") or "").strip().lower()

    @staticmethod
    def _has_current_version_backtest(*, user_id: int, source_id: int, code_hash: str) -> bool:
        if not source_id or not code_hash:
            return False
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id FROM qd_backtest_runs
                WHERE user_id = ? AND source_id = ? AND code_hash = ? AND status = 'success'
                ORDER BY id DESC LIMIT 1
                """,
                (int(user_id), int(source_id), str(code_hash)),
            )
            found = cur.fetchone() is not None
            cur.close()
        return found

    @staticmethod
    def _validate_execution_account(markets: tuple[str, ...], exchange_id: str, execution_mode: str) -> None:
        if execution_mode != "live":
            return
        market_set = set(markets)
        if len(market_set) != 1:
            raise StrategyDeploymentError("strategyV2.mixedMarketLiveUnsupported", exchange_id=exchange_id)
        market = next(iter(market_set), "")
        if market == "Crypto" and exchange_id not in supported_crypto_exchange_ids():
            raise StrategyDeploymentError("strategyV2.cryptoCredentialRequired", exchange_id=exchange_id)
        if market == "USStock" and exchange_id not in {"alpaca", "ibkr", "tiger", "webull", "forthright"}:
            raise StrategyDeploymentError("strategyV2.stockCredentialRequired", exchange_id=exchange_id)
        if market == "HKStock" and exchange_id not in {"tiger", "forthright"}:
            raise StrategyDeploymentError("strategyV2.stockCredentialRequired", exchange_id=exchange_id)
        if market not in {"Crypto", "USStock", "HKStock"}:
            raise StrategyDeploymentError("strategyV2.liveMarketUnsupported", exchange_id=exchange_id)
        if not is_trading_venue_enabled(exchange_id):
            raise StrategyDeploymentError("strategyV2.tradingVenueDisabled", exchange_id=exchange_id)

    @staticmethod
    def _validate_manifest_products(
        manifest: dict[str, Any], exchange_id: str, execution_mode: str,
        *, instruments: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if execution_mode != "live":
            return []
        instruments = instruments if instruments is not None else (
            (manifest.get("universe") or {}).get("instruments") or []
        )
        products: list[dict[str, Any]] = []
        for item in instruments:
            if str(item.get("market") or "") != "Crypto":
                continue
            market_type = str(item.get("market_type") or "spot").strip().lower()
            symbol = str(item.get("symbol") or "").strip().upper()
            try:
                product = resolve_runtime_instrument(
                    asset_id=int(item.get("asset_id") or 0),
                    market="Crypto",
                    symbol=symbol,
                    exchange_id=exchange_id,
                    market_type=market_type,
                    product_type=str(item.get("product_type") or ""),
                )
            except AssetResolutionError as exc:
                raise StrategyDeploymentError(
                    str(exc), exchange_id=exchange_id, symbol=symbol, market_type=market_type,
                ) from exc
            product_type = str(product.get("product_type") or PRODUCT_CRYPTO).strip().lower()
            if product_type != PRODUCT_CRYPTO:
                if not supports_equity_product(
                    exchange_id,
                    product_type,
                    market_type,
                    str(product.get("api_family") or market_type),
                ):
                    raise StrategyDeploymentError(
                        "strategyV2.equityProductUnsupported", exchange_id=exchange_id,
                        symbol=symbol, market_type=market_type,
                    )
            products.append({
                "market": "Crypto",
                "asset_id": int(product.get("asset_id") or 0),
                "symbol": symbol,
                "exchange_id": exchange_id,
                "market_type": market_type,
                "instrument_id": str(product.get("instrument_id") or ""),
                "settle_currency": str(product.get("settle_currency") or ""),
                "product_type": product_type,
                "api_family": str(product.get("api_family") or market_type),
                "underlying_market": str(product.get("underlying_market") or ""),
                "underlying_symbol": str(product.get("underlying_symbol") or ""),
                "product_meta": dict(product.get("product_meta") or {}),
            })
        deduped: dict[tuple[int, str, str], dict[str, Any]] = {}
        for item in products:
            key = (
                int(item.get("asset_id") or 0),
                str(item.get("exchange_id") or "").lower(),
                str(item.get("market_type") or "spot").lower(),
            )
            deduped[key] = item
        return list(deduped.values())

    @staticmethod
    def _resolve_live_instruments(
        *, user_id: int, manifest: Any, execution_mode: str, exchange_id: str = "",
    ) -> list[dict[str, Any]] | None:
        if execution_mode != "live" or getattr(manifest.universe, "kind", "static") == "static":
            return None
        from app.services.strategy_v2.service import StrategyV2BacktestService

        now = datetime.now(timezone.utc)
        try:
            candidates, _ = StrategyV2BacktestService().resolve_candidates(
                user_id=int(user_id),
                manifest=manifest,
                start_date=now,
                end_date=now,
            )
        except StrategyV2ContractError as exc:
            code = exc.code.partition(":")[0]
            if code not in {"strategyV2.universeNotFound", "strategyV2.universeTooLarge",
                            "strategyV2.universeHistoryUnavailable"}:
                raise
            raise StrategyDeploymentError(
                code, exchange_id=exchange_id, universe=str(manifest.universe.reference or ""),
            ) from exc
        return candidates

    @staticmethod
    def _validate_live_quote_currency(
        *,
        markets: tuple[str, ...],
        instruments: list[dict[str, Any]] | None,
        products: list[dict[str, Any]],
        execution_mode: str,
    ) -> str:
        if execution_mode not in {"live", "signal"}:
            return ""
        currencies: set[str] = set()
        product_index = {
            (
                int(item.get("asset_id") or 0),
                str(item.get("symbol") or "").strip().upper(),
                str(item.get("market_type") or "spot").strip().lower(),
            ): item
            for item in products
            if isinstance(item, dict)
        }
        source = instruments or []
        for item in source:
            market = str(item.get("market") or "").strip()
            if market == "USStock":
                currencies.add("USD")
                continue
            if market == "HKStock":
                currencies.add("HKD")
                continue
            if market in {"CNStock", "AStock"}:
                currencies.add("CNY")
                continue
            symbol = str(item.get("symbol") or "").strip().upper()
            if market == "Forex":
                pair = symbol.split(":", 1)[-1].split("@", 1)[0]
                quote = pair.rsplit("/", 1)[1] if "/" in pair else (pair[-3:] if len(pair) == 6 else "")
                if quote:
                    currencies.add(quote)
                continue
            if market != "Crypto":
                continue
            asset_id = int(item.get("asset_id") or 0)
            market_type = str(item.get("market_type") or "spot").strip().lower()
            product = product_index.get((asset_id, symbol, market_type))
            if not product and asset_id <= 0:
                product = next(
                    (
                        candidate
                        for (
                            _candidate_asset_id,
                            candidate_symbol,
                            candidate_market_type,
                        ), candidate in product_index.items()
                        if candidate_symbol == symbol and candidate_market_type == market_type
                    ),
                    {},
                )
            product = product or {}
            meta = product.get("product_meta") if isinstance(product.get("product_meta"), dict) else {}
            currency = str(
                meta.get("settlement_currency")
                or meta.get("quote_currency")
                or product.get("settle_currency")
                or (symbol.rsplit("/", 1)[1] if "/" in symbol else "")
            ).strip().upper()
            if currency:
                currencies.add(currency)
        if not source and len(markets) == 1:
            market = str(markets[0])
            if market == "USStock":
                currencies.add("USD")
            elif market == "HKStock":
                currencies.add("HKD")
            elif market in {"CNStock", "AStock"}:
                currencies.add("CNY")
        if len(currencies) > 1:
            if execution_mode == "live":
                raise StrategyV2ContractError("strategyV2.mixedQuoteCurrencyLiveUnsupported")
            return ""
        fallback = "USDT" if len(markets) == 1 and str(markets[0]) == "Crypto" else ""
        return next(iter(currencies), fallback)

    @staticmethod
    def _validate_bot_product_compatibility(
        *, bot_type: str, instrument_products: list[dict[str, Any]],
    ) -> None:
        if str(bot_type or "").strip().lower() != "grid":
            return
        if any(
            str(item.get("api_family") or "").strip().lower() == "stock"
            for item in instrument_products
            if isinstance(item, dict)
        ):
            raise StrategyV2ContractError("strategyV2.equityRobotUnsupported")

    @staticmethod
    def _manifest_symbol(manifest: dict[str, Any]) -> str:
        universe = manifest.get("universe") or {}
        if universe.get("reference"):
            return f"universe:{universe['reference']}"
        instruments = universe.get("instruments") or []
        if len(instruments) == 1:
            return str(instruments[0].get("symbol") or "")
        return f"basket:{len(instruments)}"

    @staticmethod
    def _manifest_market_type(manifest: dict[str, Any]) -> str:
        instruments = (manifest.get("universe") or {}).get("instruments") or []
        values = {str(item.get("market_type") or "spot") for item in instruments}
        return next(iter(values)) if len(values) == 1 else "mixed"

    @staticmethod
    def _supports_contract_leverage(manifest: dict[str, Any]) -> bool:
        universe = manifest.get("universe") or {}
        instruments = universe.get("instruments") or []
        return bool(instruments) and all(
            str(item.get("market") or "") == "Crypto"
            and str(item.get("market_type") or "").lower() == "swap"
            for item in instruments
        )


_service: StrategyV2DeploymentService | None = None


def get_strategy_v2_deployment_service() -> StrategyV2DeploymentService:
    global _service
    if _service is None:
        _service = StrategyV2DeploymentService()
    return _service
