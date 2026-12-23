"""Portfolio price fetching helpers."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Dict, Iterable, Tuple

from app.services.kline import KlineService
from app.services.market.entitlements import submit_market
from app.utils.logger import get_logger

logger = get_logger(__name__)

_kline_service = KlineService()


def portfolio_executor_workers() -> int:
    """Return worker count for portfolio price fetching."""
    try:
        value = int(os.getenv("PORTFOLIO_EXECUTOR_WORKERS", "3"))
        return value if value > 0 else 3
    except Exception:
        return 3


executor = ThreadPoolExecutor(max_workers=portfolio_executor_workers())


def get_single_price(market: str, symbol: str, force_refresh: bool = False) -> dict:
    """Fetch a public price subject to the market scheduler and provider budgets."""
    try:
        price_data = _kline_service.get_realtime_price(
            market,
            symbol,
            force_refresh=force_refresh,
        )

        return {
            "market": market,
            "symbol": symbol,
            "price": price_data.get("price", 0),
            "change": price_data.get("change", 0),
            "changePercent": price_data.get("changePercent", 0),
            "source": price_data.get("source", "unknown"),
            "timestamp": price_data.get("timestamp"),
            "stale": price_data.get("stale", False),
        }
    except Exception as exc:
        logger.error("Failed to fetch price %s:%s - %s", market, symbol, exc)
        return {
            "market": market,
            "symbol": symbol,
            "price": 0,
            "change": 0,
            "changePercent": 0,
            "source": "error",
        }


def fetch_price_map(
    market_symbols: Iterable[Tuple[str, str]],
    *,
    force_refresh: bool = False,
    timeout: float = 10,
) -> Dict[str, dict]:
    """Fetch unique market/symbol prices in parallel and return a keyed map."""
    from app.services.market.equity_quotes import EQUITIES, display_equity_prices

    jobs, groups = {}, {}
    for market, symbol in dict.fromkeys(market_symbols):
        if not market or not symbol:
            continue
        if market in EQUITIES:
            groups.setdefault(market, []).append(symbol)
        else:
            jobs[submit_market(executor, get_single_price, market, symbol, force_refresh)] = market, symbol
    for market, symbols in groups.items():
        jobs[submit_market(executor, display_equity_prices, market, symbols, refresh=force_refresh)] = market, None

    price_map = {}
    done, pending = wait(jobs, timeout=timeout)
    for job in pending:
        job.cancel()
    for job in done:
        market, symbol = jobs[job]
        try:
            if symbol:
                price_map[f"{market}:{symbol}"] = job.result()
            else:
                for name, price in job.result().items():
                    price_map[f"{market}:{name}"] = {
                        "market": market, "symbol": name,
                        **{k: v for k, v in price.items() if not k.startswith("_")},
                    }
        except Exception as exc:
            logger.warning("Price fetch failed for %s: %s", market, exc)
    return price_map
