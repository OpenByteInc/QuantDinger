"""Strategy API V2 orchestration for compilation and backtests."""

from __future__ import annotations

import hashlib
import math
import os
from app.services.market.entitlements import owned_reads, submit_market
from time import perf_counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Any, Callable

import pandas as pd

from app.data_sources.errors import MarketDataUnavailableError
from app.services.backtest.metrics import (
    benchmark_level_curve,
    calculate_benchmark_relative_metrics,
)
from app.services.backtest_limits import (
    BacktestRangeLimitError,
    backtest_warmup_calendar_days,
    validate_backtest_range,
)
from app.services.fundamental_data import get_fundamental_data_service
from app.services.factors import FactorError
from app.services.custom_factors import get_custom_factor
from app.services.instrument_rules import InstrumentRulesProvider, get_instrument_rules_provider
from app.services.market.instrument_products import PRODUCT_CRYPTO
from app.services.market.product_catalog import get_catalog_product
from app.services.market_schedule import equity_bar_session_date
from app.services.universe import UniverseService, get_universe_service
from app.utils.logger import get_logger
from app.utils.request_priority import current_priority, request_priority

from .contract import StrategyV2ContractError, inspect_strategy_v2
from .factor_benchmark import FactorBenchmarkEngine
from .factor_research import FactorResearchEngine
from .frequencies import SUPPORTED_SUBSCRIPTION_FREQUENCIES, normalize_frequency, periods_per_year
from .instruments import instrument_key_from_metadata
from .models import InstrumentSpec, StrategyManifest
from .market_data import load_strategy_frame
from .equity import EQUITY_MARKETS
from .equity_data import EquityHistoryNotStartedError, load_backtest_frame
from .sandbox import run_strategy_backtest_isolated
from .runtime import StrategyV2BacktestRunner
from .readiness import (
    asian_daily_pool,
    calendar_day_range,
    fundamental_shortfalls,
    validate_fundamentals,
    validate_universe_history,
    validate_warmup,
    warmup_shortfalls,
)
from .snapshot import MarketDataSnapshotStore, canonical_frame_bytes
from .storage import StrategyBacktestRepository, compact_backtest_result


logger = get_logger(__name__)


def strategy_universe_symbol_limit(frequency: str) -> int:
    standard_limit = max(
        1,
        int(os.getenv("STRATEGY_V2_MAX_SYMBOLS", "600") or 600),
    )
    normalized_frequency = normalize_frequency(frequency)
    if normalized_frequency not in {"1d", "1w"}:
        return standard_limit
    daily_limit = max(
        1,
        int(os.getenv("STRATEGY_V2_MAX_DAILY_SYMBOLS", "1200") or 1200),
    )
    return max(standard_limit, daily_limit)


class StrategyV2BacktestService:
    def __init__(
        self,
        *,
        repository: StrategyBacktestRepository | None = None,
        universe_service: UniverseService | None = None,
        frame_fetcher: Callable[..., pd.DataFrame] | None = None,
        fundamental_enricher: Callable[[dict[str, pd.DataFrame], list[dict[str, Any]]], dict[str, pd.DataFrame]] | None = None,
        data_kind: str = "market",
        data_source: str = "system_market_data_router",
        snapshot_store: MarketDataSnapshotStore | None = None,
        instrument_rules_provider: InstrumentRulesProvider | None = None,
    ) -> None:
        self.repository = repository or StrategyBacktestRepository()
        self.universe_service = universe_service or get_universe_service()
        self.frame_fetcher = frame_fetcher or load_strategy_frame
        self.backtest_frame_fetcher = frame_fetcher or load_backtest_frame
        self.fundamental_enricher = fundamental_enricher
        self.data_kind = str(data_kind or "market")
        self.data_source = str(data_source or "system_market_data_router")
        self.snapshot_store = snapshot_store or MarketDataSnapshotStore()
        self.instrument_rules_provider = instrument_rules_provider or get_instrument_rules_provider()

    def compile(self, code: str) -> dict[str, Any]:
        return inspect_strategy_v2(code).manifest.metadata()

    @owned_reads
    def research_factor(
        self,
        *,
        user_id: int,
        code: str,
        start_date: datetime,
        end_date: datetime,
        factor_id: str,
        factor_params: dict[str, Any] | None = None,
        groups: int = 5,
        holding_period: int = 5,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        neutralize_industry: bool = False,
    ) -> dict[str, Any]:
        program = inspect_strategy_v2(code)
        manifest = program.manifest
        if manifest.strategy_type != "portfolio":
            raise StrategyV2ContractError("strategyV2.factorResearchPortfolioOnly")
        candidates, universe_id = self.resolve_candidates(
            user_id=user_id,
            manifest=manifest,
            start_date=start_date,
            end_date=end_date,
        )
        _attach_catalog_products(candidates)
        minimum_symbols = 3
        if len(candidates) < minimum_symbols:
            raise StrategyV2ContractError(
                f"strategyV2.factorResearchUniverseTooSmall:{minimum_symbols}"
            )
        frequency = manifest.driving_frequency
        custom_factor = (
            get_custom_factor(user_id, factor_id)
            if str(factor_id).lower().startswith("custom:")
            else None
        )
        factor_warmup = (
            int(custom_factor.get("default_warmup_bars") or 1)
            if custom_factor
            else FactorResearchEngine.warmup_bars(factor_id, factor_params)
        )
        warmup_bars = max(
            40,
            manifest.warmup_bars,
            factor_warmup,
        )
        fetch_start = start_date - timedelta(days=_warmup_calendar_days(frequency, warmup_bars, candidates))
        _enforce_backtest_range(
            candidates=candidates,
            timeframe=frequency,
            start_date=start_date,
            end_date=end_date,
            warmup_bars=warmup_bars,
            fetch_start=fetch_start,
        )
        frames, skipped = self.fetch_frames(candidates, frequency, fetch_start, end_date)
        if not frames:
            raise StrategyV2ContractError("strategyV2.noMarketData")
        if len(frames) < minimum_symbols:
            raise StrategyV2ContractError(
                f"strategyV2.factorResearchUsableUniverseTooSmall:{minimum_symbols}"
            )
        factor_fundamental_fields = (
            set(custom_factor.get("required_fields") or [])
            if custom_factor
            else FactorResearchEngine.required_fields(factor_id)
        )
        if manifest.fundamental_dependencies or factor_fundamental_fields:
            enricher = self.fundamental_enricher or get_fundamental_data_service().enrich_panel
            frames = enricher(frames, candidates)
        result = FactorResearchEngine().run(
            frames=frames,
            factor_id=factor_id,
            factor_params=factor_params,
            start_date=start_date,
            end_date=end_date,
            groups=groups,
            holding_period=holding_period,
            commission=commission,
            slippage=slippage,
            neutralize_industry=neutralize_industry,
            members=candidates,
            annualization_periods=periods_per_year(
                frequency,
                {str(item.get("market") or "") for item in candidates},
            ),
            custom_factor=custom_factor,
        )
        result.update({
            "manifest": manifest.metadata(),
            "universeId": universe_id,
            "symbolsRequested": len(candidates),
            "symbolsUsed": len(frames),
            "symbolsSkipped": skipped,
        })
        return result

    @owned_reads
    def research_universe_factor(
        self,
        *,
        user_id: int,
        universe_id: int,
        frequency: str,
        start_date: datetime,
        end_date: datetime,
        factor_id: str,
        factor_params: dict[str, Any] | None = None,
        groups: int = 5,
        holding_period: int = 5,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        neutralize_industry: bool = False,
        direction: int = 1,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        normalized_frequency = normalize_frequency(frequency)
        if normalized_frequency not in SUPPORTED_SUBSCRIPTION_FREQUENCIES:
            raise StrategyV2ContractError(
                f"strategyV2.unsupportedFrequency:{normalized_frequency}"
            )

        universe = self.universe_service.get_universe(user_id, int(universe_id))
        validate_universe_history(universe, start_date)
        candidates = self.universe_service.candidate_members(
            user_id,
            int(universe_id),
            start=start_date.date(),
            end=end_date.date(),
        )
        candidates = _canonical_members(candidates)
        limit = strategy_universe_symbol_limit(normalized_frequency)
        if len(candidates) > limit:
            raise StrategyV2ContractError("strategyV2.universeTooLarge")
        _attach_catalog_products(candidates)

        minimum_symbols = 3
        if len(candidates) < minimum_symbols:
            raise StrategyV2ContractError(
                f"strategyV2.factorResearchUniverseTooSmall:{minimum_symbols}"
            )
        custom_factor = (
            get_custom_factor(user_id, factor_id)
            if str(factor_id).lower().startswith("custom:")
            else None
        )
        factor_warmup = (
            int(custom_factor.get("default_warmup_bars") or 1)
            if custom_factor
            else FactorResearchEngine.warmup_bars(factor_id, factor_params)
        )
        warmup_bars = max(
            40,
            factor_warmup,
        )
        fetch_start = start_date - timedelta(
            days=_warmup_calendar_days(normalized_frequency, warmup_bars, candidates)
        )
        _enforce_backtest_range(
            candidates=candidates,
            timeframe=normalized_frequency,
            start_date=start_date,
            end_date=end_date,
            warmup_bars=warmup_bars,
            fetch_start=fetch_start,
        )
        if on_progress:
            on_progress({"phase": "loading_universe", "percent": 5})
        frames, skipped = self.fetch_frames(
            candidates,
            normalized_frequency,
            fetch_start,
            end_date,
        )
        if on_progress:
            on_progress({"phase": "factor_research", "percent": 65})
        if not frames:
            raise StrategyV2ContractError("strategyV2.noMarketData")
        if len(frames) < minimum_symbols:
            raise StrategyV2ContractError(
                f"strategyV2.factorResearchUsableUniverseTooSmall:{minimum_symbols}"
            )
        required_fields = (
            set(custom_factor.get("required_fields") or [])
            if custom_factor
            else FactorResearchEngine.required_fields(factor_id)
        )
        if neutralize_industry:
            required_fields.add("industry")
        if required_fields - {"open", "high", "low", "close", "volume", "amount"}:
            enricher = self.fundamental_enricher or get_fundamental_data_service().enrich_panel
            frames = enricher(frames, candidates)

        markets = sorted({str(item.get("market") or "") for item in candidates if item.get("market")})
        universe_metadata = {
            "id": int(universe_id),
            "code": str(universe.get("code") or ""),
            "name": str(universe.get("name") or ""),
            "nameI18nKey": str(universe.get("name_i18n_key") or ""),
            "market": str(universe.get("market") or ""),
            "memberCount": len(candidates),
            "historyFrom": universe.get("history_from"),
        }
        manifest = {
            "strategyType": "factor_research",
            "primaryFrequency": normalized_frequency,
            "drivingFrequency": normalized_frequency,
            "frequencies": [normalized_frequency],
            "markets": markets,
            "universe": {
                "kind": "managed",
                "reference": f"UNIVERSE:{universe.get('code') or universe_id}",
                "instruments": [],
            },
        }
        result = FactorResearchEngine().run(
            frames=frames,
            factor_id=factor_id,
            factor_params=factor_params,
            start_date=start_date,
            end_date=end_date,
            groups=groups,
            holding_period=holding_period,
            commission=commission,
            slippage=slippage,
            neutralize_industry=neutralize_industry,
            members=candidates,
            annualization_periods=periods_per_year(normalized_frequency, set(markets)),
            custom_factor=custom_factor,
            direction=direction,
        )
        result.update({
            "warmupBars": warmup_bars,
            "researchMode": "universe",
            "manifest": manifest,
            "universeId": int(universe_id),
            "universe": universe_metadata,
            "frequency": normalized_frequency,
            "symbolsRequested": len(candidates),
            "symbolsUsed": len(frames),
            "symbolsSkipped": skipped,
        })
        return result

    @owned_reads
    def benchmark_universe_factors(
        self,
        *,
        user_id: int,
        universe_id: int,
        frequency: str,
        start_date: datetime,
        end_date: datetime,
        factors: list[dict[str, Any]],
        groups: int = 5,
        holding_period: int = 5,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        neutralize_industry: bool = False,
        train_fraction: float = 0.6,
        false_discovery_rate: float = 0.1,
        minimum_oos_observations: int = 12,
        minimum_abs_oos_ic: float = 0.02,
        minimum_coverage: float = 0.5,
        evaluation_mode: str = "segmented",
        combine: bool = False,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        normalized_frequency = normalize_frequency(frequency)
        if normalized_frequency not in SUPPORTED_SUBSCRIPTION_FREQUENCIES:
            raise StrategyV2ContractError(
                f"strategyV2.unsupportedFrequency:{normalized_frequency}"
            )
        maximum_factors = max(
            2,
            int(os.getenv("FACTOR_BENCHMARK_MAX_FACTORS", "40") or 40),
        )
        normalized_factors: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in factors or []:
            if not isinstance(item, dict):
                continue
            factor_id = str(item.get("factorId") or "").strip().lower()
            if not factor_id or factor_id in seen:
                continue
            seen.add(factor_id)
            normalized_factors.append({
                "factorId": factor_id,
                "direction": -1 if item.get("direction") == -1 else 1,
                "weight": float(item.get("weight", 1)),
                "factorParams": (
                    dict(item.get("factorParams") or {})
                    if isinstance(item.get("factorParams"), dict)
                    else {}
                ),
            })
        if len(normalized_factors) < 2:
            raise StrategyV2ContractError("strategyV2.factorBenchmarkMinimumFactors:2")
        if len(normalized_factors) > maximum_factors:
            raise StrategyV2ContractError(
                f"strategyV2.factorBenchmarkTooManyFactors:{maximum_factors}"
            )
        if evaluation_mode not in {"full", "segmented"}:
            raise StrategyV2ContractError("factor.invalidParams")
        if any(not math.isfinite(item["weight"]) or item["weight"] <= 0 for item in normalized_factors):
            raise StrategyV2ContractError("factor.invalidParams")

        universe = self.universe_service.get_universe(user_id, int(universe_id))
        validate_universe_history(universe, start_date)
        candidates = self.universe_service.candidate_members(
            user_id,
            int(universe_id),
            start=start_date.date(),
            end=end_date.date(),
        )
        candidates = _canonical_members(candidates)
        limit = strategy_universe_symbol_limit(normalized_frequency)
        if len(candidates) > limit:
            raise StrategyV2ContractError("strategyV2.universeTooLarge")
        _attach_catalog_products(candidates)
        if len(candidates) < 3:
            raise StrategyV2ContractError("strategyV2.factorResearchUniverseTooSmall:3")

        custom_factors = {
            item["factorId"]: get_custom_factor(user_id, item["factorId"])
            for item in normalized_factors
            if item["factorId"].startswith("custom:")
        }
        warmup_bars = max(
            40,
            *[
                int(custom_factors[item["factorId"]].get("default_warmup_bars") or 1)
                if item["factorId"] in custom_factors
                else FactorResearchEngine.warmup_bars(item["factorId"], item["factorParams"])
                for item in normalized_factors
            ],
        )
        fetch_start = start_date - timedelta(
            days=_warmup_calendar_days(
                normalized_frequency, warmup_bars, candidates
            )
        )
        _enforce_backtest_range(
            candidates=candidates,
            timeframe=normalized_frequency,
            start_date=start_date,
            end_date=end_date,
            warmup_bars=warmup_bars,
            fetch_start=fetch_start,
        )
        frames, skipped = self.fetch_frames(
            candidates,
            normalized_frequency,
            fetch_start,
            end_date,
        )
        if len(frames) < 3:
            raise StrategyV2ContractError(
                "strategyV2.factorResearchUsableUniverseTooSmall:3"
            )
        benchmark_required_fields = set().union(*[
            set(custom_factors[item["factorId"]].get("required_fields") or [])
            if item["factorId"] in custom_factors
            else FactorResearchEngine.required_fields(item["factorId"])
            for item in normalized_factors
        ])
        if neutralize_industry:
            benchmark_required_fields.add("industry")
        if benchmark_required_fields - {"open", "high", "low", "close", "volume", "amount"}:
            enricher = (
                self.fundamental_enricher
                or get_fundamental_data_service().enrich_panel
            )
            frames = enricher(frames, candidates)

        markets = sorted({
            str(item.get("market") or "")
            for item in candidates
            if item.get("market")
        })
        annualization = periods_per_year(normalized_frequency, set(markets))
        results: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        engine = FactorResearchEngine()
        prepared = engine._prepare_frames(frames, engine._timestamp(end_date))
        close = engine._panel(prepared, "close")
        dates = close.index[(close.index >= engine._timestamp(start_date)) & (close.index <= engine._timestamp(end_date))][::max(1, int(holding_period))]
        panels = []
        component_weights = []
        for completed, item in enumerate(normalized_factors):
            if on_progress:
                on_progress({"phase": "computing_factors", "percent": round(20 + 65 * completed / len(normalized_factors)), "completed": completed, "total": len(normalized_factors)})
            try:
                panel = engine._factor_panel(prepared, item["factorId"], close, item["factorParams"], dates, custom_factor=custom_factors.get(item["factorId"]))
                results.append(engine.run(
                    frames=frames,
                    factor_id=item["factorId"],
                    factor_params=item["factorParams"],
                    start_date=start_date,
                    end_date=end_date,
                    groups=groups,
                    holding_period=holding_period,
                    commission=commission,
                    slippage=slippage,
                    neutralize_industry=neutralize_industry,
                    members=candidates,
                    annualization_periods=annualization,
                    include_factor_correlation=False,
                    custom_factor=custom_factors.get(item["factorId"]),
                    factor_panel=panel,
                    direction=item["direction"],
                ))
                panels.append(panel * item["direction"])
                component_weights.append(item["weight"])
            except (FactorError, ValueError) as exc:
                errors.append({"factorId": item["factorId"], "error": str(exc)})
        if not results:
            raise StrategyV2ContractError("strategyV2.factorBenchmarkNoSuccessfulFactors")

        combined_result = None
        if combine and not errors:
            from .factor_portfolio import combine_rank_panels
            membership = engine._membership_panel(candidates, close.index, close.columns)
            combined = combine_rank_panels(panels, component_weights, membership)
            try:
                combined_result = engine.run(
                    frames=frames, factor_id="combined", factor_panel=combined,
                    start_date=start_date, end_date=end_date, groups=groups,
                    holding_period=holding_period, commission=commission, slippage=slippage,
                    neutralize_industry=neutralize_industry, members=candidates,
                    annualization_periods=annualization, include_factor_correlation=False,
                )
            except (FactorError, ValueError) as exc:
                errors.append({"factorId": "combined", "error": str(exc)})

        if on_progress:
            on_progress({"phase": "validating", "percent": 90})
        benchmark = FactorBenchmarkEngine().run(
            results,
            train_fraction=train_fraction,
            false_discovery_rate=false_discovery_rate,
            minimum_oos_observations=minimum_oos_observations,
            minimum_abs_oos_ic=minimum_abs_oos_ic,
            minimum_coverage=minimum_coverage,
            holding_period=holding_period,
        )
        universe_metadata = {
            "id": int(universe_id),
            "code": str(universe.get("code") or ""),
            "name": str(universe.get("name") or ""),
            "nameI18nKey": str(universe.get("name_i18n_key") or ""),
            "market": str(universe.get("market") or ""),
            "memberCount": len(candidates),
            "historyFrom": universe.get("history_from"),
        }
        manifest = {
            "strategyType": "factor_benchmark",
            "primaryFrequency": normalized_frequency,
            "drivingFrequency": normalized_frequency,
            "frequencies": [normalized_frequency],
            "markets": markets,
            "universe": {
                "kind": "managed",
                "reference": f"UNIVERSE:{universe.get('code') or universe_id}",
                "instruments": [],
            },
        }
        benchmark.update({
            "warmupBars": warmup_bars,
            "combinationRequested": bool(combine),
            "evaluationMode": evaluation_mode,
            "factorSpecifications": normalized_factors,
            "combinedResult": combined_result,
            "portfolios": [{"factorId": item["factorId"], "portfolio": item["portfolio"], "direction": item["direction"], "dataCoverage": item["dataCoverage"]} for item in results],
            "researchMode": "benchmark",
            "manifest": manifest,
            "universeId": int(universe_id),
            "universe": universe_metadata,
            "frequency": normalized_frequency,
            "symbolsRequested": len(candidates),
            "symbolsUsed": len(frames),
            "symbolsSkipped": skipped,
            "factorResults": results,
            "errors": errors,
            "executionAssumptions": {
                "holdingPeriod": max(1, int(holding_period)),
                "groups": max(2, min(10, int(groups))),
                "commission": float(commission),
                "slippage": float(slippage),
                "neutralized": bool(neutralize_industry),
                "startDate": str(start_date.date()),
                "endDate": str(end_date.date()),
            },
        })
        benchmark["summary"].update({
            "requestedFactorCount": len(normalized_factors),
            "failedFactorCount": len(errors),
        })
        if evaluation_mode == "full":
            metrics = {row["factorId"]: row for row in results}
            for row in benchmark["rankings"]:
                item = metrics[row["factorId"]]
                row["portfolio"] = item["portfolio"]
                row["icir"] = item["icir"]
            benchmark["rankings"].sort(key=lambda row: (-row["portfolio"]["netReturn"], row["factorId"]))
            for rank, row in enumerate(benchmark["rankings"], 1):
                row["rank"] = rank
            benchmark["summary"]["bestFactorId"] = benchmark["rankings"][0]["factorId"]
            benchmark["summary"]["bestFactorScore"] = None
        benchmark["summary"]["rankedFirstFactorId"] = benchmark["rankings"][0]["factorId"]
        return benchmark

    @owned_reads
    def run(
        self,
        *,
        user_id: int,
        code: str,
        start_date: datetime,
        end_date: datetime,
        initial_capital: float,
        leverage_enabled: bool = False,
        leverage: float = 1.0,
        commission: float = 0.0005,
        slippage: float = 0.0005,
        params: dict[str, Any] | None = None,
        persist: bool = True,
        strategy_id: int | None = None,
        source_id: int | None = None,
        strategy_name: str = "",
        instrument_rules_snapshot_id: str = "",
        analysis_only: bool = False,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[int | None, dict[str, Any]]:
        started_at = perf_counter()

        def emit(phase: str, percent: int, **details: Any) -> None:
            if on_progress:
                on_progress({"phase": phase, "percent": percent, **details})

        emit("preparing", 5)
        program = inspect_strategy_v2(code)
        manifest = program.manifest
        custom_factor_cache = {
            str(reference).lower(): get_custom_factor(user_id, reference)
            for reference in manifest.factor_dependencies
            if str(reference).lower().startswith("custom:")
        }
        custom_warmup_bars = max(
            [int(item.get("default_warmup_bars") or 1) for item in custom_factor_cache.values()],
            default=0,
        )
        effective_warmup_bars = max(manifest.warmup_bars, custom_warmup_bars)
        if end_date <= start_date:
            raise StrategyV2ContractError("strategyV2.invalidDateRange")
        if initial_capital <= 0:
            raise StrategyV2ContractError("strategyV2.invalidInitialCapital")

        candidates, universe_id = self.resolve_candidates(
            user_id=user_id,
            manifest=manifest,
            start_date=start_date,
            end_date=end_date,
        )
        if not candidates:
            raise StrategyV2ContractError("strategyV2.universeHasNoData")

        instrument_products = _attach_catalog_products(candidates)

        frequency = manifest.driving_frequency
        _validate_product_frequencies(instrument_products, manifest.frequencies)
        local_daily = asian_daily_pool(frequency, candidates)
        requested_start, requested_end = start_date, end_date
        replay_start, replay_end = start_date, end_date
        if local_daily and calendar_day_range(start_date, end_date):
            requested_start = pd.Timestamp(start_date).tz_localize("Asia/Shanghai")
            requested_end = pd.Timestamp(end_date).tz_localize("Asia/Shanghai")
            replay_start = requested_start.tz_convert(None).to_pydatetime()
            replay_end = requested_end.tz_convert(None).to_pydatetime()
        fetch_starts = {
            item: replay_start
            - timedelta(days=_warmup_calendar_days(item, effective_warmup_bars, candidates))
            for item in manifest.frequencies
        }
        for item in manifest.frequencies:
            _enforce_backtest_range(
                candidates=candidates,
                timeframe=item,
                start_date=start_date,
                end_date=end_date,
                warmup_bars=effective_warmup_bars,
                fetch_start=fetch_starts[item],
            )
        data_at = perf_counter()
        emit(
            "loading_market_data",
            15,
            symbols=len(candidates),
            frequency=frequency,
        )
        frequency_frames, skipped = self.fetch_frequency_frames(
            candidates,
            manifest.frequencies,
            fetch_starts,
            replay_end,
        )
        frames = frequency_frames.get(frequency, {})
        equity_failures = [
            item for item in skipped
            if str(item.get("reason", "")).startswith("strategyV2.equity")
            and not (manifest.universe.kind == "dynamic" and item.get("historyStartsAfterEnd"))
        ]
        if equity_failures:
            raise StrategyV2ContractError(equity_failures[0]["reason"])
        if not frames:
            raise StrategyV2ContractError("strategyV2.noMarketData")
        if manifest.universe.kind == "static":
            validate_warmup(frequency_frames, effective_warmup_bars, replay_start, candidates)
        else:
            shortfalls = warmup_shortfalls(
                frequency_frames,
                effective_warmup_bars,
                replay_start,
                candidates,
            )
            if shortfalls:
                excluded_symbols = {item["symbol"] for item in shortfalls}
                remaining_symbols = set(frames) - excluded_symbols
                if not remaining_symbols:
                    validate_warmup(
                        frequency_frames,
                        effective_warmup_bars,
                        replay_start,
                        candidates,
                    )
                for item_frames in frequency_frames.values():
                    for symbol in excluded_symbols:
                        item_frames.pop(symbol, None)
                skipped.extend({
                    "symbol": item["symbol"],
                    "frequency": item["frequency"],
                    "reason": "strategyV2.insufficientWarmupData",
                    "availableBars": item["count"],
                    "requiredBars": item["required"],
                } for item in shortfalls)
                frames = frequency_frames.get(frequency, {})
        custom_required_fields = set().union(*[
            set(item.get("required_fields") or [])
            for item in custom_factor_cache.values()
        ]) if custom_factor_cache else set()
        custom_fundamental_fields = custom_required_fields - {
            "open", "high", "low", "close", "volume", "amount"
        }
        if manifest.fundamental_dependencies or custom_fundamental_fields:
            enricher = self.fundamental_enricher or get_fundamental_data_service().enrich_panel
            frames = enricher(frames, candidates)
            frequency_frames[frequency] = frames
            if manifest.universe.kind == "dynamic":
                required = {
                    _normalize_field(item)
                    for item in manifest.fundamental_dependencies
                } | {_normalize_field(item) for item in custom_fundamental_fields}
                fundamental_gaps = fundamental_shortfalls(frames, required)
                if fundamental_gaps:
                    excluded_fields: dict[str, set[str]] = {}
                    for item in fundamental_gaps:
                        excluded_fields.setdefault(item["symbol"], set()).add(item["field"])
                    excluded_symbols = set(excluded_fields)
                    remaining_symbols = set(frames) - excluded_symbols
                    if not remaining_symbols:
                        validate_fundamentals(frames, required)
                    for item_frames in frequency_frames.values():
                        for symbol in excluded_symbols:
                            item_frames.pop(symbol, None)
                    skipped.extend({
                        "symbol": symbol,
                        "reason": "strategyV2.fundamentalDataMissing",
                        "missingFields": sorted(excluded_fields[symbol]),
                    } for symbol in sorted(excluded_symbols))
                    frames = frequency_frames.get(frequency, {})
            else:
                self.validate_fundamental_dependencies(frames, manifest)

        emit(
            "preparing_simulation",
            45,
            symbols=len(frames),
            marketDataSeconds=round(perf_counter() - data_at, 3),
        )

        available_universe_members = frozenset(frames)

        def resolve_universe(reference: str, timestamp: pd.Timestamp) -> list[str]:
            del reference
            if not universe_id:
                return [item["key"] for item in candidates]
            day = equity_bar_session_date(timestamp, candidates[0]["market"]) if local_daily else timestamp.date()
            members = self.universe_service.resolve_members(user_id, universe_id, as_of=day)
            return list(dict.fromkeys(
                key
                for item in members
                if (key := _member_key(item)) in available_universe_members
            ))

        rules_snapshot = None
        if any(str(item.get("market") or "") == "Crypto" for item in candidates):
            rules_snapshot = self.instrument_rules_provider.historical_snapshot(
                candidates,
                snapshot_id=instrument_rules_snapshot_id,
                as_of=_instrument_rules_as_of(frames, end_date),
                persist=self.data_kind == "market" and persist,
            )

        replay_at = perf_counter()
        emit("running_simulation", 52, bars=sum(len(frame.index) for frame in frames.values()))
        default_universe_members = [item["key"] for item in candidates]
        universe_members_by_date: dict[str, list[str]] = {}
        if universe_id:
            first = pd.to_datetime(replay_start, utc=True)
            last = pd.to_datetime(replay_end, utc=True)
            trading_dates = set()
            for frame in frames.values():
                index = pd.to_datetime(frame.index, utc=True)
                selected = index[(index >= first) & (index <= last)]
                trading_dates.update(selected if local_daily else selected.normalize().unique())
            for stamp in sorted(trading_dates):
                universe_members_by_date[stamp.date().isoformat()] = resolve_universe(
                    manifest.universe.reference,
                    stamp,
                )
        result = run_strategy_backtest_isolated(
            code=code,
            frames=frames,
            frequency_frames=frequency_frames,
            initial_capital=initial_capital,
            params=params,
            leverage_enabled=leverage_enabled,
            leverage=leverage,
            commission=commission,
            slippage=slippage,
            universe_members_by_date=universe_members_by_date,
            default_universe_members=default_universe_members,
            instrument_rules=rules_snapshot.metadata() if rules_snapshot is not None else None,
            custom_factors=custom_factor_cache,
            start_date=replay_start,
            end_date=replay_end,
            timeout=max(
                30.0,
                float(os.getenv("STRATEGY_BACKTEST_SANDBOX_TIMEOUT_SECONDS", "900") or 900),
            ),
            max_memory_mb=int(
                os.getenv("STRATEGY_BACKTEST_SANDBOX_MEMORY_MB", "4096") or 4096
            ),
        )
        report_at = perf_counter()
        emit(
            "building_report",
            74,
            simulationSeconds=round(report_at - replay_at, 3),
            executions=int(result.get("totalExecutions") or 0),
        )
        if analysis_only:
            execution_count = int(result.get("totalExecutions") or 0)
            closed_count = int(result.get("totalTrades") or 0)
            result.update({
                "manifest": manifest.metadata(),
                "universeId": universe_id,
                "symbolsRequested": len(candidates),
                "symbolsUsed": len(frames),
                "symbolsSkipped": skipped,
                "resultStatus": (
                    "no_signals"
                    if execution_count == 0
                    else "open_position_only"
                    if closed_count == 0
                    else "completed_trades"
                ),
            })
            return None, result
        result["reviewCandles"] = _build_review_candle_snapshots(
            frames,
            result.get("closedTrades") or [],
            source_frequency=frequency,
            start_date=replay_start,
            end_date=replay_end,
        )
        benchmark_spec = _benchmark_for_manifest(manifest)
        benchmark_frame = None
        benchmark_frequency = frequency
        benchmark_error = ""
        if benchmark_spec is not None:
            benchmark_frame = frames.get(benchmark_spec.key)
            if benchmark_frame is None:
                try:
                    benchmark_frequency = _benchmark_frequency_for_window(
                        benchmark_spec.market,
                        frequency,
                        int((end_date - start_date).total_seconds()),
                    )
                    benchmark_frame = self.backtest_frame_fetcher(
                        benchmark_spec.market,
                        benchmark_spec.symbol,
                        benchmark_frequency,
                        replay_start,
                        replay_end,
                        market_type=benchmark_spec.market_type,
                        exchange_id=benchmark_spec.exchange_id,
                    )
                except Exception as exc:
                    benchmark_error = str(exc)[:240]
        benchmark_return_frame = benchmark_frame
        if benchmark_frame is not None and "equity_model" in benchmark_frame:
            benchmark_return_frame = benchmark_frame.copy()
            benchmark_return_frame["close"] *= benchmark_return_frame["signal_factor"]
        benchmark = _build_benchmark_result(
            benchmark_spec,
            benchmark_return_frame,
            result.get("equityCurve") or [],
            initial_capital,
            error=benchmark_error,
        )
        result.update(benchmark)
        result["excessReturn"] = float(result.get("totalReturn") or 0.0) - float(result.get("benchmarkTotalReturn") or 0.0)
        benchmark_markets = (benchmark_spec.market,) if benchmark_spec is not None else manifest.markets
        result["benchmarkRelativeMetrics"] = calculate_benchmark_relative_metrics(
            result.get("equityCurve") or [],
            benchmark_level_curve(benchmark_return_frame),
            benchmark=benchmark_spec.key if benchmark_spec is not None else None,
            frequency=benchmark_frequency,
            annualization_factor=periods_per_year(benchmark_frequency, benchmark_markets),
            market=benchmark_spec.market if benchmark_spec is not None else "",
        )
        timeframe_provenance = {
            item: [
                _frame_provenance(
                    key,
                    frame,
                    snapshot_store=(
                        self.snapshot_store
                        if self.data_kind == "market" and persist
                        else None
                    ),
                )
                for key, frame in item_frames.items()
            ]
            for item, item_frames in frequency_frames.items()
        }
        result["dataProvenance"] = {
            "kind": self.data_kind,
            "source": self.data_source,
            "requestedStart": requested_start.isoformat(),
            "requestedEnd": requested_end.isoformat(),
            "frequency": frequency,
            "frequencies": list(manifest.frequencies),
            "symbols": timeframe_provenance.get(frequency, []),
            "timeframes": timeframe_provenance,
            "benchmark": _frame_provenance(
                benchmark_spec.key,
                benchmark_frame,
                snapshot_store=self.snapshot_store if self.data_kind == "market" and persist else None,
            )
            if benchmark_spec is not None and benchmark_frame is not None and not benchmark_frame.empty
            else None,
        }
        execution_count = int(result.get("totalExecutions") or 0)
        closed_count = int(result.get("totalTrades") or 0)
        result["resultStatus"] = (
            "no_signals"
            if execution_count == 0
            else "open_position_only"
            if closed_count == 0
            else "completed_trades"
        )
        result["diagnostics"] = {
            **(result.get("diagnostics") or {}),
            "symbolsRequested": len(candidates),
            "symbolsUsed": len(frames),
            "symbolsSkipped": skipped,
            "universeId": universe_id,
            "sourceControlled": True,
        }
        result["executionAssumptions"] = {
            "equityModel": "cash_equity_v1" if any("equity_model" in frame for frame in frames.values()) else None,
            "equityPriceBasis": "raw_execution_point_in_time_adjusted_signals",
            "equityDataSource": "yahoo_split_normalization_reversed",
            "equityFeeModel": "commission_plus_estimated_hk_cn_stock_taxes_us_broker_commission_only",
            "equityDividendPolicy": "gross_receivable_until_known_payment_date",
            "equityLimitations": ([
                "historical_rules_may_use_current_catalog",
                "dividend_payment_dates_and_withholding_may_be_missing",
                "rights_delistings_borrow_and_us_regulatory_fees_not_modeled",
                "odd_lot_liquidity_and_price_limit_queue_not_modeled",
            ] if any("equity_model" in frame for frame in frames.values()) else []),
            "engineVersion": StrategyV2BacktestRunner.VERSION,
            "fillRule": "scheduled_current_open_or_signal_next_open",
            "preFillValuationRule": StrategyV2BacktestRunner.PREFILL_VALUATION_POLICY,
            "protectionRule": "gap_open_then_intrabar_trigger",
            "intrabarMode": "conservative",
            "barClosePolicy": "closed_bars_only",
            "initialCapital": initial_capital,
            "startDate": start_date.date().isoformat(),
            "endDate": end_date.date().isoformat(),
            "leverageEnabled": bool(leverage_enabled),
            "leverage": float(leverage if leverage_enabled else 1.0),
            "commission": float(commission),
            "slippage": float(slippage),
            "cryptoRebalanceToleranceQuote": 10.0,
            "subLotClosePolicy": "reconcile_up_to_10_quote_with_cash_and_fees",
            "fundingMode": "not_modeled",
            "exchangeEquityProducts": instrument_products,
            "corporateActionsMode": (
                "split_and_dividend_entitlements"
                if any("equity_model" in frame for frame in frames.values())
                else "underlying_us_equity_series"
                if any(
                    str(item.get("product_type") or "").strip().lower() == "direct_equity"
                    for item in instrument_products
                )
                else "venue_price_series"
            ),
            "drivingFrequency": frequency,
            "frequencies": list(manifest.frequencies),
            "higherTimeframePolicy": "completed_before_driving_bar_close",
        }

        persistence_at = perf_counter()
        emit("persisting_result", 92, reportSeconds=round(persistence_at - report_at, 3))
        run_id = None
        if persist:
            if self.data_kind != "market":
                raise StrategyV2ContractError("strategyV2.fixturePersistenceForbidden")
            run_id = self.repository.persist_run(
                user_id=user_id,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
                source_id=source_id,
                market=",".join(manifest.markets) or "Mixed",
                symbol=_manifest_symbol(manifest),
                timeframe=frequency,
                start_date=start_date.date().isoformat(),
                end_date=end_date.date().isoformat(),
                initial_capital=initial_capital,
                commission=commission,
                slippage=slippage,
                leverage=float(leverage if leverage_enabled else 1),
                manifest=manifest.metadata(),
                params=dict(params or {}),
                result=result,
                code=code,
            )
        completed_at = perf_counter()
        logger.info("Strategy V2 backtest timing run_id=%s symbols=%s frequency=%s seconds=%s", run_id, len(frames), frequency, {
            "prepare": round(data_at - started_at, 6),
            "market_data_and_rules": round(replay_at - data_at, 6),
            "simulation": round(report_at - replay_at, 6),
            "report_and_snapshots": round(persistence_at - report_at, 6),
            "persistence": round(completed_at - persistence_at, 6),
            "total": round(completed_at - started_at, 6),
        })
        delivery_result = compact_backtest_result(result)
        emit(
            "completed",
            100,
            runId=run_id,
            totalSeconds=round(completed_at - started_at, 3),
        )
        return run_id, delivery_result

    def resolve_candidates(
        self,
        *,
        user_id: int,
        manifest: StrategyManifest,
        start_date: datetime,
        end_date: datetime,
    ) -> tuple[list[dict[str, Any]], int | None]:
        if manifest.universe.kind == "static":
            return [_instrument_member(item) for item in manifest.universe.instruments], None

        reference = manifest.universe.reference
        universe = next((item for item in self.universe_service.list_universes(user_id) if _universe_matches(item, reference)), None)
        if not universe:
            raise StrategyV2ContractError(f"strategyV2.universeNotFound:{reference}")
        validate_universe_history(universe, start_date)
        universe_id = int(universe.get("id") or 0)
        members = self.universe_service.candidate_members(
            user_id,
            universe_id,
            start=start_date.date(),
            end=end_date.date(),
        )
        candidates = _canonical_members(members)
        limit = strategy_universe_symbol_limit(manifest.driving_frequency)
        if len(candidates) > limit:
            raise StrategyV2ContractError("strategyV2.universeTooLarge")
        return candidates, universe_id

    def fetch_frames(
        self,
        candidates: list[dict[str, Any]],
        frequency: str,
        start_date: datetime,
        end_date: datetime,
        *,
        exchange_config: dict[str, Any] | None = None,
        strict_data_source: bool = False,
    ) -> tuple[dict[str, pd.DataFrame], list[dict[str, Any]]]:
        frames: dict[str, pd.DataFrame] = {}
        skipped: list[dict[str, Any]] = []

        def fetch(member: dict[str, Any]):
            frame = self.frame_fetcher(
                member["market"],
                member["symbol"],
                frequency,
                start_date,
                end_date,
                market_type=member.get("market_type") or "",
                exchange_id=member.get("exchange_id") or "",
                instrument_id=member.get("instrument_id") or "",
                api_family=member.get("api_family") or "",
                **({"exchange_config": exchange_config} if exchange_config is not None else {}),
                **({"strict_data_source": True} if strict_data_source else {}),
            )
            return member, frame

        workers = min(8, max(1, len(candidates)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="strategy-v2-data") as executor:
            futures = {
                submit_market(executor, fetch, member): member for member in candidates
            }
            for future in as_completed(futures):
                member = futures[future]
                try:
                    member, frame = future.result()
                    if frame is None or frame.empty:
                        skipped.append({"symbol": member.get("key") or "", "reason": "strategyV2.noMarketData"})
                        continue
                    frames[member["key"]] = frame
                except Exception as exc:
                    if strict_data_source:
                        raise RuntimeError(
                            f"strategyV2.executionMarketDataUnavailable:{exc}"
                        ) from exc
                    if isinstance(exc, MarketDataUnavailableError):
                        skipped.append({
                            "symbol": member.get("key") or "",
                            "reason": str(exc),
                            "market_data_error": exc.failure.as_dict(),
                        })
                    else:
                        skipped.append({"symbol": member.get("key") or "", "reason": str(exc)[:240]})
        return dict(sorted(frames.items())), skipped

    def fetch_frequency_frames(
        self,
        candidates: list[dict[str, Any]],
        frequencies: tuple[str, ...],
        start_dates: dict[str, datetime],
        end_date: datetime,
        *,
        exchange_config: dict[str, Any] | None = None,
        strict_data_source: bool = False,
    ) -> tuple[dict[str, dict[str, pd.DataFrame]], list[dict[str, Any]]]:
        """Load every declared timeframe and retain only complete symbol bundles."""
        bundles: dict[str, dict[str, pd.DataFrame]] = {
            frequency: {} for frequency in frequencies
        }
        skipped: list[dict[str, Any]] = []

        @request_priority(current_priority())
        def fetch(member: dict[str, Any], frequency: str):
            frame = self.backtest_frame_fetcher(
                member["market"],
                member["symbol"],
                frequency,
                start_dates[frequency],
                end_date,
                market_type=member.get("market_type") or "",
                exchange_id=member.get("exchange_id") or "",
                instrument_id=member.get("instrument_id") or "",
                api_family=member.get("api_family") or "",
                **({"exchange_config": exchange_config} if exchange_config is not None else {}),
                **({"strict_data_source": True} if strict_data_source else {}),
            )
            return member, frequency, frame

        requests = [
            (member, frequency)
            for frequency in frequencies
            for member in candidates
        ]
        workers = min(8, max(1, len(requests)))
        with ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix="strategy-v2-timeframes",
        ) as executor:
            futures = {
                submit_market(executor, fetch, member, frequency): (member, frequency)
                for member, frequency in requests
            }
            for future in as_completed(futures):
                member, frequency = futures[future]
                try:
                    _, _, frame = future.result()
                    if frame is None or frame.empty:
                        skipped.append({
                            "symbol": member.get("key") or "",
                            "frequency": frequency,
                            "reason": "strategyV2.noMarketData",
                        })
                        continue
                    bundles[frequency][member["key"]] = frame
                except Exception as exc:
                    if strict_data_source:
                        raise RuntimeError(
                            f"strategyV2.executionMarketDataUnavailable:{exc}"
                        ) from exc
                    item: dict[str, Any] = {
                        "symbol": member.get("key") or "",
                        "frequency": frequency,
                        "reason": str(exc)[:240],
                    }
                    if isinstance(exc, MarketDataUnavailableError):
                        item["market_data_error"] = exc.failure.as_dict()
                    if isinstance(exc, EquityHistoryNotStartedError):
                        item["historyStartsAfterEnd"] = True
                        item["firstAvailableAt"] = exc.first_available
                    skipped.append(item)

        complete_symbols = set.intersection(
            *(set(frames) for frames in bundles.values())
        ) if bundles else set()
        for frequency, frames in bundles.items():
            bundles[frequency] = {
                key: frames[key]
                for key in sorted(frames)
                if key in complete_symbols
            }
        return bundles, skipped

    @staticmethod
    def validate_fundamental_dependencies(frames: dict[str, pd.DataFrame], manifest: StrategyManifest) -> None:
        required = {_normalize_field(item) for item in manifest.fundamental_dependencies}
        validate_fundamentals(frames, required)


def _enforce_backtest_range(
    *,
    candidates: list[dict[str, Any]],
    timeframe: str,
    start_date: datetime,
    end_date: datetime,
    warmup_bars: int,
    fetch_start: datetime,
) -> None:
    errors: list[dict[str, Any]] = []
    checked_markets: set[str] = set()
    for candidate in candidates:
        market = str(candidate.get("market") or "")
        validation_market = (
            str(candidate.get("underlying_market") or "USStock")
            if str(candidate.get("product_type") or "").strip().lower() == "direct_equity"
            else market
        )
        if validation_market in checked_markets:
            continue
        checked_markets.add(validation_market)
        error = validate_backtest_range(
            market=validation_market,
            symbol=str(candidate.get("underlying_symbol") or candidate.get("symbol") or ""),
            timeframe=timeframe,
            start_date=start_date,
            end_date=end_date,
            warmup_bars=warmup_bars,
            fetch_start=fetch_start,
        )
        if error:
            errors.append(error)
    if errors:
        raise BacktestRangeLimitError(min(errors, key=lambda item: int(item["max_days"])))


def _instrument_member(item: InstrumentSpec) -> dict[str, Any]:
    return {
        "key": item.key,
        "market": item.market,
        "symbol": item.symbol,
        "exchange_id": item.exchange_id,
        "market_type": item.market_type,
        "instrument_id": item.instrument_id,
    }


def _instrument_rules_as_of(
    frames: dict[str, pd.DataFrame],
    requested_end: datetime,
) -> datetime:
    """Use the last common market-data timestamp for historical rule lookup."""
    timestamps = []
    for frame in frames.values():
        if frame is None or frame.empty:
            continue
        timestamp = pd.Timestamp(frame.index.max())
        if timestamp.tzinfo is not None:
            timestamp = timestamp.tz_convert("UTC").tz_localize(None)
        timestamps.append(timestamp)
    if not timestamps:
        return requested_end

    end_timestamp = pd.Timestamp(requested_end)
    if end_timestamp.tzinfo is not None:
        end_timestamp = end_timestamp.tz_convert("UTC").tz_localize(None)
    return min(end_timestamp, *timestamps).to_pydatetime()


def _attach_catalog_products(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach exact venue product metadata used by data routing and reporting."""
    products: list[dict[str, Any]] = []
    for member in candidates:
        if (
            str(member.get("market") or "").strip() != "Crypto"
            or not str(member.get("exchange_id") or "").strip()
        ):
            continue
        try:
            product = get_catalog_product(
                market="Crypto",
                symbol=str(member.get("symbol") or ""),
                exchange_id=str(member.get("exchange_id") or ""),
                market_type=str(member.get("market_type") or "spot"),
            )
        except Exception as exc:
            logger.debug("Product catalog lookup unavailable during backtest preparation: %s", exc)
            continue
        if not product:
            continue
        member["instrument_id"] = str(product.get("instrument_id") or member.get("instrument_id") or "")
        member["product_type"] = str(product.get("product_type") or PRODUCT_CRYPTO)
        member["api_family"] = str(product.get("api_family") or member.get("market_type") or "spot")
        member["underlying_market"] = str(product.get("underlying_market") or "")
        member["underlying_symbol"] = str(product.get("underlying_symbol") or "")
        if member["product_type"] != PRODUCT_CRYPTO:
            products.append({
                "symbol": str(member.get("symbol") or ""),
                "exchange_id": str(member.get("exchange_id") or ""),
                "market_type": str(member.get("market_type") or "spot"),
                "instrument_id": member["instrument_id"],
                "product_type": member["product_type"],
                "api_family": member["api_family"],
                "underlying_market": str(product.get("underlying_market") or ""),
                "underlying_symbol": str(product.get("underlying_symbol") or ""),
            })
    return products


def _validate_product_frequencies(
    products: list[dict[str, Any]],
    frequencies: tuple[str, ...],
) -> None:
    if not any(str(item.get("api_family") or "").lower() == "reality" for item in products):
        return
    allowed = {"1m", "5m", "15m", "1h", "4h", "1d"}
    unsupported = sorted({str(value or "").strip().lower() for value in frequencies} - allowed)
    if unsupported:
        raise StrategyV2ContractError(
            f"strategyV2.bitgetRealityTimeframeUnsupported:{','.join(unsupported)}"
        )


def _validate_warmup_history(frequency_frames, warmup_bars: int, start_date: datetime) -> None:
    validate_warmup(frequency_frames, warmup_bars, start_date)


def _warmup_calendar_days(frequency: str, warmup_bars: int, candidates=()) -> int:
    """Keep the legacy helper available for internal callers and tests."""
    days = backtest_warmup_calendar_days(frequency, warmup_bars)
    normalized = str(frequency).lower()
    if warmup_bars > 0 and normalized == "1d" and any(
        item.get("market") in EQUITY_MARKETS for item in candidates
    ):
        # A short lookback must extend past a weekend or exchange holiday.
        days = max(days, warmup_bars + 10)
    if warmup_bars > 0 and normalized.endswith(("m", "h")) and any(
        item.get("market") in {"USStock", "HKStock", "AStock"}
        or str(item.get("underlying_market") or "") in {"USStock", "HKStock", "AStock"}
        or str(item.get("product_type") or "").strip().lower() == "direct_equity"
        for item in candidates
    ):
        hours = float(normalized[:-1]) / (60 if normalized.endswith("m") else 1)
        # Four trading hours per session also covers the shortest stock market
        # in a mixed universe; allow weekends and a holiday safety margin.
        days = max(days, 7, math.ceil(warmup_bars * hours / 4 * 7 / 5 * 1.5))
    return days


def _benchmark_for_manifest(manifest: StrategyManifest) -> InstrumentSpec | None:
    if manifest.benchmark is not None:
        return manifest.benchmark

    instruments: list[InstrumentSpec] = list(manifest.universe.instruments)
    instrument_keys = {item.key for item in instruments}
    for subscription in manifest.subscriptions:
        for instrument in subscription.instruments:
            if instrument.key not in instrument_keys:
                instruments.append(instrument)
                instrument_keys.add(instrument.key)

    if manifest.strategy_type == "portfolio":
        markets = {item.market for item in instruments}
        # Only infer a benchmark when the market mapping is unambiguous.  A
        # silent SPY fallback for crypto, HK or mixed portfolios produces a
        # plausible-looking but semantically wrong excess-return series.
        if markets == {"USStock"}:
            return InstrumentSpec(market="USStock", symbol="SPY", market_type="spot")
        if markets == {"Crypto"}:
            first = instruments[0] if instruments else None
            return InstrumentSpec(
                market="Crypto",
                symbol="BTC/USDT",
                exchange_id=first.exchange_id if first else "",
                market_type="spot",
            )
        return None

    if not instruments:
        return None
    instrument = instruments[0]
    if instrument.market == "Crypto" and instrument.market_type == "swap":
        return InstrumentSpec(
            market="Crypto",
            symbol=instrument.symbol,
            exchange_id=instrument.exchange_id,
            market_type="spot",
        )
    return instrument


def _build_benchmark_result(
    instrument: InstrumentSpec | None,
    frame: pd.DataFrame | None,
    equity_curve: list[dict[str, Any]],
    initial_capital: float,
    *,
    error: str = "",
) -> dict[str, Any]:
    metadata = instrument.metadata() if instrument is not None else None
    if instrument is None or frame is None or frame.empty or not equity_curve:
        return {
            "benchmark": metadata,
            "benchmarkStatus": "unavailable",
            "benchmarkError": error or "strategyV2.benchmarkDataUnavailable",
            "benchmarkCurve": [],
            "benchmarkTotalReturn": 0.0,
        }
    close = pd.to_numeric(frame["close"], errors="coerce").dropna().sort_index()
    if close.empty:
        return {
            "benchmark": metadata,
            "benchmarkStatus": "unavailable",
            "benchmarkError": "strategyV2.benchmarkDataUnavailable",
            "benchmarkCurve": [],
            "benchmarkTotalReturn": 0.0,
        }
    # Equity payloads are UTC ISO instants. Keep the internal alignment index
    # UTC-naive because market frames are normalized to UTC-naive indexes.
    timestamps = pd.DatetimeIndex(pd.to_datetime(
        [item["time"] for item in equity_curve],
        errors="coerce",
        utc=True,
    )).tz_convert(None)
    coverage_start = pd.Timestamp(close.index.min())
    last_bar_open = pd.Timestamp(close.index.max())
    # Market-data indexes represent the *opening* instant of each bar.  Treating
    # the final open as the coverage boundary incorrectly marks a complete 15m
    # benchmark as partial when the strategy equity curve contains observations
    # from the remaining minutes of that same bar.  Extend coverage by exactly
    # one inferred bar -- never farther -- so stale prices still cannot leak into
    # later missing periods.
    unique_index = pd.DatetimeIndex(close.index).drop_duplicates().sort_values()
    deltas = unique_index.to_series().diff().dropna()
    positive_deltas = deltas[deltas > pd.Timedelta(0)]
    bar_interval = positive_deltas.median() if not positive_deltas.empty else pd.Timedelta(0)
    coverage_end = (
        last_bar_open + bar_interval - pd.Timedelta(microseconds=1)
        if bar_interval > pd.Timedelta(0)
        else last_bar_open
    )
    covered_timestamps = timestamps[(timestamps >= coverage_start) & (timestamps <= coverage_end)]
    aligned = close.reindex(close.index.union(covered_timestamps)).sort_index().ffill().reindex(covered_timestamps)
    aligned = aligned.dropna()
    if aligned.empty or float(aligned.iloc[0]) <= 0:
        return {
            "benchmark": metadata,
            "benchmarkStatus": "unavailable",
            "benchmarkError": "strategyV2.benchmarkAlignmentUnavailable",
            "benchmarkCurve": [],
            "benchmarkTotalReturn": 0.0,
        }
    base = float(aligned.iloc[0])
    curve = [
        {
            "time": pd.Timestamp(timestamp).tz_localize("UTC").isoformat().replace("+00:00", "Z"),
            "value": round(float(initial_capital) * float(value) / base, 8),
        }
        for timestamp, value in aligned.items()
    ]
    total_return = (float(curve[-1]["value"]) / float(initial_capital) - 1.0) * 100.0
    coverage_ratio = float(len(aligned)) / float(len(timestamps)) if len(timestamps) else 0.0
    status = "available" if len(aligned) == len(timestamps) else "partial"
    return {
        "benchmark": metadata,
        "benchmarkStatus": status,
        "benchmarkError": "" if status == "available" else "strategyV2.benchmarkPartialCoverage",
        "benchmarkCurve": curve,
        "benchmarkTotalReturn": total_return,
        "benchmarkCoverageStart": coverage_start.tz_localize("UTC").isoformat().replace("+00:00", "Z"),
        "benchmarkCoverageEnd": coverage_end.tz_localize("UTC").isoformat().replace("+00:00", "Z"),
        "benchmarkCoverageRatio": coverage_ratio,
    }


def _frame_provenance(
    key: str,
    frame: pd.DataFrame,
    *,
    snapshot_store: MarketDataSnapshotStore | None = None,
) -> dict[str, Any]:
    fingerprint = hashlib.sha256(canonical_frame_bytes(frame)).hexdigest()
    snapshot = snapshot_store.save(frame) if snapshot_store is not None else {}
    return {
        "instrument": key,
        "bars": int(len(frame.index)),
        "firstBar": str(pd.Timestamp(frame.index.min())) if not frame.empty else "",
        "lastBar": str(pd.Timestamp(frame.index.max())) if not frame.empty else "",
        "contentHash": fingerprint,
        **snapshot,
    }


_REVIEW_FREQUENCIES: tuple[tuple[str, str, int], ...] = (
    ("1m", "1min", 60),
    ("3m", "3min", 180),
    ("5m", "5min", 300),
    ("15m", "15min", 900),
    ("30m", "30min", 1800),
    ("1H", "1h", 3600),
    ("4H", "4h", 14400),
    ("1D", "1D", 86400),
    ("1W", "1W", 604800),
)


def _build_review_candle_snapshots(
    frames: dict[str, pd.DataFrame],
    trades: list[dict[str, Any]],
    *,
    source_frequency: str,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    max_bars: int = 3000,
    max_symbols: int = 12,
) -> dict[str, dict[str, Any]]:
    """Persist bounded OHLCV-only snapshots for fast, reproducible trade review."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for trade in trades or []:
        symbol = _review_instrument_key((trade or {}).get("symbol"))
        if symbol and symbol in frames:
            grouped.setdefault(symbol, []).append(trade)
    timeframe, rule, source_seconds = _review_frequency_spec(source_frequency)
    snapshots: dict[str, dict[str, Any]] = {}
    for symbol in list(grouped)[:max(1, int(max_symbols or 1))]:
        frame = frames.get(symbol)
        if frame is None or frame.empty:
            continue
        timestamps = [
            pd.to_datetime(item.get(field), errors="coerce", utc=True)
            for item in grouped[symbol]
            for field in ("entry_time", "exit_time")
        ]
        timestamps = [item for item in timestamps if not pd.isna(item)]
        if not timestamps:
            continue
        trade_entry = min(timestamps).tz_convert(None)
        trade_exit = max(timestamps).tz_convert(None)
        requested_start = (
            pd.to_datetime(start_date, errors="coerce", utc=True).tz_convert(None)
            if start_date is not None
            else pd.NaT
        )
        requested_end = (
            pd.to_datetime(end_date, errors="coerce", utc=True).tz_convert(None)
            if end_date is not None
            else pd.NaT
        )
        entry = requested_start if not pd.isna(requested_start) else trade_entry
        exit_at = requested_end if not pd.isna(requested_end) else trade_exit
        span_seconds = max(source_seconds, int((exit_at - entry).total_seconds()))
        if not pd.isna(requested_start) and not pd.isna(requested_end):
            window_start = entry
            window_end = exit_at
        else:
            padding_seconds = max(source_seconds * 8, int(span_seconds * 0.05))
            window_start = entry - pd.Timedelta(seconds=padding_seconds)
            window_end = exit_at + pd.Timedelta(seconds=padding_seconds)
        if not _review_window_fits(window_start, window_end, source_seconds, max_bars):
            # Review candles follow the strategy timeframe. When the full
            # backtest range does not fit the bar budget, focus on the span
            # that contains trades instead of coarsening the candles; the
            # tail crop below keeps the most recent trades if that span is
            # still too long.
            trade_padding = pd.Timedelta(seconds=source_seconds * 8)
            window_start = max(window_start, trade_entry - trade_padding)
            window_end = min(window_end, trade_exit + trade_padding)
        candle_frame = _resample_review_frame(frame, rule, window_start, window_end)
        if candle_frame.empty:
            continue
        if len(candle_frame.index) > max_bars:
            candle_frame = candle_frame.iloc[-max_bars:]
        snapshots[symbol] = {
            "timeframe": timeframe,
            "candles": [
                {
                    "time": int(pd.Timestamp(index).tz_localize("UTC").timestamp()),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                }
                for index, row in candle_frame.iterrows()
            ],
        }
    return snapshots


def _review_instrument_key(value: object) -> str:
    """Map a hedged position key back to the market-data instrument key."""
    symbol = str(value or "").strip()
    base, separator, suffix = symbol.rpartition("::")
    if separator and suffix.strip().lower() in {"long", "short"}:
        return base
    return symbol


def _review_frequency_spec(value: str) -> tuple[str, str, int]:
    normalized = str(value or "").strip().lower()
    return next(
        (item for item in _REVIEW_FREQUENCIES if item[0].lower() == normalized),
        ("1D", "1D", 86400),
    )


def _review_frequency_seconds(value: str) -> int:
    return _review_frequency_spec(value)[2]


def _review_window_fits(
    start: pd.Timestamp,
    end: pd.Timestamp,
    bar_seconds: int,
    max_bars: int,
) -> bool:
    span_seconds = max(0, int((end - start).total_seconds()))
    return span_seconds // max(1, bar_seconds) + 2 <= max(1, max_bars)


def _benchmark_frequency_for_window(market: str, source_frequency: str, span_seconds: int) -> str:
    label, _, _ = _review_frequency_for_window(source_frequency, span_seconds, max_bars=3000)
    frequency = normalize_frequency(label)
    if market in EQUITY_MARKETS:
        # Use supported stock bars and keep intraday comparisons intraday.
        return {"3m": "5m", "4h": "1h", "1w": "1d"}.get(frequency, frequency)
    return frequency


def _review_frequency_for_window(
    source_frequency: str,
    span_seconds: int,
    *,
    max_bars: int,
) -> tuple[str, str, int]:
    source_seconds = _review_frequency_seconds(source_frequency)
    choices = [item for item in _REVIEW_FREQUENCIES if item[2] >= source_seconds]
    for item in choices:
        if span_seconds // item[2] + 2 <= max(1, max_bars):
            return item
    return choices[-1] if choices else _REVIEW_FREQUENCIES[-1]


def _resample_review_frame(
    frame: pd.DataFrame,
    rule: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    columns = {str(column).lower(): column for column in frame.columns}
    required = {name: columns.get(name) for name in ("open", "high", "low", "close", "volume")}
    if any(value is None for value in required.values()):
        return pd.DataFrame()
    source = frame[[required[name] for name in ("open", "high", "low", "close", "volume")]].copy()
    source.columns = ["open", "high", "low", "close", "volume"]
    index = pd.DatetimeIndex(pd.to_datetime(source.index, errors="coerce", utc=True)).tz_convert(None)
    source.index = index
    source = source[~source.index.isna()].sort_index()
    source = source.loc[(source.index >= start) & (source.index <= end)]
    if source.empty:
        return source
    for column in source.columns:
        source[column] = pd.to_numeric(source[column], errors="coerce")
    return source.resample(rule, label="right", closed="right").agg({
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }).dropna(subset=["open", "high", "low", "close"])


def _member_key(member: dict[str, Any]) -> str:
    return instrument_key_from_metadata(member)


def _canonical_members(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates = []
    hk_members = {}
    for item in members:
        key = _member_key(item)
        member = {**item, "key": key}
        if item.get("market") == "HKStock":
            # Share the data, callback and ledger identity without rewriting source snapshots.
            member["symbol"] = key.split(":", 1)[1]
            if key in hk_members:
                previous = hk_members[key]
                periods = list(previous.get("membership_periods") or [])
                for period in member.get("membership_periods") or []:
                    if period not in periods:
                        periods.append(period)
                if periods:
                    previous["membership_periods"] = periods
                continue
            hk_members[key] = member
        candidates.append(member)
    return candidates


def _universe_matches(item: dict[str, Any], reference: str) -> bool:
    ref = str(reference or "").strip().upper()
    if ref.startswith("POOL:"):
        ref = ref.split(":", 1)[1]
    source_ref = str(item.get("source_ref") or "").strip().upper()
    code = str(item.get("code") or "").strip().upper()
    if ref == source_ref or ref == code:
        return True
    symbol = ref.split(":", 1)[-1]
    aliases = {
        "000300.SH": "CSI300",
        "000905.SH": "CSI500",
        "SPX": "SP500",
        "NDX": "NASDAQ100",
    }
    return source_ref == symbol or code == symbol or code == aliases.get(symbol, "")


def _normalize_field(value: str) -> str:
    aliases = {
        "PE": "pe_ratio",
        "PB": "pb_ratio",
        "ROE": "return_on_equity",
        "MARKET_CAP": "market_cap",
        "REVENUE_GROWTH": "revenue_growth",
        "DEBT_TO_EQUITY": "debt_to_equity",
        "FREE_CASH_FLOW": "free_cash_flow",
    }
    raw = str(value or "").strip().upper()
    return aliases.get(raw, raw.lower())


def _manifest_symbol(manifest: StrategyManifest) -> str:
    if manifest.universe.reference:
        return f"universe:{manifest.universe.reference}"
    values = [item.symbol for item in manifest.universe.instruments]
    return values[0] if len(values) == 1 else f"basket:{len(values)}"
