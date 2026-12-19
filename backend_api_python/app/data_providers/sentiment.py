"""Market sentiment indicator fetchers (VIX, DXY, Fear&Greed, etc.)."""
from __future__ import annotations

import math

import requests
from typing import Any, Dict

from app.utils.logger import get_logger

logger = get_logger(__name__)


def fetch_fear_greed_index() -> Dict[str, Any]:
    """Fetch Fear & Greed Index from alternative.me (crypto)."""
    try:
        url = "https://api.alternative.me/fng/?limit=1"
        logger.debug("Fetching Fear & Greed Index from %s", url)
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        if data.get("data"):
            item = data["data"][0]
            value = int(item["value"])
            classification = item.get("value_classification", "Neutral")
            logger.info("Fear & Greed Index fetched: %d (%s)", value, classification)
            return {
                "value": value,
                "classification": classification,
                "timestamp": int(item.get("timestamp", 0)),
                "source": "alternative.me",
            }
        else:
            logger.warning("Fear & Greed API returned empty data")
    except requests.exceptions.Timeout:
        logger.error("Fear & Greed Index request timeout")
    except requests.exceptions.RequestException as e:
        logger.error("Fear & Greed Index request failed: %s", e)
    except Exception as e:
        logger.error("Failed to fetch Fear & Greed Index: %s", e)

    return {}


def _closes(symbol):
    import yfinance as yf

    frame = yf.Ticker(symbol).history(period="5d")
    if frame is None or frame.empty:
        raise ValueError("No history")
    rows = [(stamp.date().isoformat(), float(value)) for stamp, value in frame["Close"].items()]
    if not all(math.isfinite(v) and v > 0 for _, v in rows):
        raise ValueError("Invalid observation")
    return rows


def _change(values):
    if len(values) < 2 or not values[-2]:
        return None
    return round((values[-1] / values[-2] - 1) * 100, 2)


def fetch_vix() -> Dict[str, Any]:
    try:
        rows = _closes("^VIX")
    except Exception as exc:
        logger.warning("Missing ^VIX history: %s", type(exc).__name__)
        return {}
    stamp, current = rows[-1]
    if current < 12:
        level, cn, en = "very_low", "极低波动 - 市场极度乐观", "Very Low - Extreme Optimism"
    elif current < 20:
        level, cn, en = "low", "低波动 - 市场稳定", "Low - Market Stable"
    elif current < 25:
        level, cn, en = "moderate", "中等波动 - 正常水平", "Moderate - Normal Level"
    elif current < 30:
        level, cn, en = "high", "高波动 - 市场担忧", "High - Market Concern"
    else:
        level, cn, en = "very_high", "极高波动 - 市场恐慌", "Very High - Market Panic"
    return {
        "value": round(current, 2), "change": _change([v for _, v in rows]),
        "level": level, "interpretation": cn, "interpretation_en": en,
        "as_of": stamp, "source": "yfinance",
    }


def fetch_dollar_index() -> Dict[str, Any]:
    try:
        rows = _closes("DX-Y.NYB")
    except Exception as exc:
        logger.warning("Missing DX-Y.NYB history: %s", type(exc).__name__)
        return {}
    stamp, current = rows[-1]
    if current > 105:
        level, cn, en = "strong", "美元强势 - 利空大宗商品/新兴市场", "Strong USD - Bearish commodities/EM"
    elif current > 100:
        level, cn, en = "moderate_strong", "美元偏强 - 关注资金流向", "Moderately Strong - Watch capital flows"
    elif current > 95:
        level, cn, en = "neutral", "美元中性 - 市场均衡", "Neutral - Market balanced"
    elif current > 90:
        level, cn, en = "moderate_weak", "美元偏弱 - 利多风险资产", "Moderately Weak - Bullish risk assets"
    else:
        level, cn, en = "weak", "美元疲软 - 利多黄金/大宗商品", "Weak USD - Bullish gold/commodities"
    return {
        "value": round(current, 2), "change": _change([v for _, v in rows]),
        "level": level, "interpretation": cn, "interpretation_en": en,
        "as_of": stamp, "source": "yfinance",
    }


def fetch_vxn() -> Dict[str, Any]:
    try:
        rows = _closes("^VXN")
    except Exception as exc:
        logger.warning("Missing ^VXN history: %s", type(exc).__name__)
        return {}
    stamp, current = rows[-1]
    if current < 15:
        level, cn, en = "very_low", "科技股极低波动 - 市场乐观", "Very Low Tech Volatility - Optimistic"
    elif current < 22:
        level, cn, en = "low", "科技股低波动 - 稳定", "Low Tech Volatility - Stable"
    elif current < 28:
        level, cn, en = "moderate", "科技股中等波动 - 正常", "Moderate Tech Volatility - Normal"
    elif current < 35:
        level, cn, en = "high", "科技股高波动 - 谨慎", "High Tech Volatility - Caution"
    else:
        level, cn, en = "very_high", "科技股极高波动 - 恐慌", "Very High Tech Volatility - Panic"
    return {
        "value": round(current, 2), "change": _change([v for _, v in rows]),
        "level": level, "interpretation": cn, "interpretation_en": en,
        "as_of": stamp, "source": "yfinance",
    }


def fetch_gvz() -> Dict[str, Any]:
    try:
        rows = _closes("^GVZ")
    except Exception as exc:
        logger.warning("Missing ^GVZ history: %s", type(exc).__name__)
        return {}
    stamp, current = rows[-1]
    if current < 12:
        level, cn, en = "very_low", "黄金低波动 - 避险需求低", "Low Gold Vol - Low safe haven demand"
    elif current < 16:
        level, cn, en = "low", "黄金稳定 - 市场平静", "Gold Stable - Market calm"
    elif current < 20:
        level, cn, en = "moderate", "黄金中等波动 - 关注避险情绪", "Moderate Gold Vol - Watch safe haven"
    elif current < 25:
        level, cn, en = "high", "黄金高波动 - 避险需求上升", "High Gold Vol - Rising safe haven demand"
    else:
        level, cn, en = "very_high", "黄金极高波动 - 市场避险", "Very High Gold Vol - Flight to safety"
    return {
        "value": round(current, 2), "change": _change([v for _, v in rows]),
        "level": level, "interpretation": cn, "interpretation_en": en,
        "as_of": stamp, "source": "yfinance",
    }


def fetch_yield_curve() -> Dict[str, Any]:
    """Compare only actual observations for the same day."""
    from app.data_providers.macro_series import get_macro_series_provider

    def series(code):
        records = get_macro_series_provider().fetch_fred_series(code, limit=10)["observations"]
        return {row["date"]: float(row["value"]) for row in records
                if row.get("date") and row.get("value") not in (None, ".", "") and math.isfinite(float(row["value"]))}

    try:
        ten, two = series("DGS10"), series("DGS2")
        dates = sorted(ten.keys() & two.keys())
        if not dates:
            return {}
        day = dates[-1]
        yield_10y, yield_2y = ten[day], two[day]
        spread = yield_10y - yield_2y
        yc_change = round(spread - (ten[dates[-2]] - two[dates[-2]]), 3) if len(dates) >= 2 else None
        if spread < -0.5:
            level, cn, en, signal = "deeply_inverted", "深度倒挂 - 强烈衰退信号", "Deeply Inverted - Strong recession signal", "bearish"
        elif spread < 0:
            level, cn, en, signal = "inverted", "收益率倒挂 - 衰退预警", "Inverted - Recession warning", "bearish"
        elif spread < 0.5:
            level, cn, en, signal = "flat", "曲线平坦 - 经济放缓信号", "Flat - Economic slowdown signal", "neutral"
        elif spread < 1.5:
            level, cn, en, signal = "normal", "正常曲线 - 经济健康", "Normal - Healthy economy", "bullish"
        else:
            level, cn, en, signal = "steep", "陡峭曲线 - 经济扩张预期", "Steep - Economic expansion expected", "bullish"

        logger.info("Yield Curve: 10Y=%.2f%%, spread=%.2f%% (%s)", yield_10y, spread, level)
        return {
            "yield_10y": round(yield_10y, 2), "yield_2y": round(yield_2y, 2),
            "spread": round(spread, 2), "change": yc_change, "as_of": day, "source": "fred",
            "level": level, "signal": signal, "interpretation": cn, "interpretation_en": en,
        }
    except Exception as exc:
        logger.debug("Treasury series unavailable: %s", type(exc).__name__)
        return {}


def fetch_put_call_ratio() -> Dict[str, Any]:
    """Legacy function name for the VIX term ratio."""
    try:
        short, long = dict(_closes("^VIX")), dict(_closes("^VIX3M"))
        dates = sorted(short.keys() & long.keys())
        if not dates:
            return {}
        day = dates[-1]
        vix_val, vix3m_val = short[day], long[day]
        ratio = vix_val / vix3m_val
        change = _change([short[d] / long[d] for d in dates])

        if ratio > 1.15:
            level, cn, en, signal = "high_fear", "VIX倒挂 - 短期恐慌情绪高涨", "VIX Backwardation - High short-term fear", "bearish"
        elif ratio > 1.0:
            level, cn, en, signal = "elevated", "轻度倒挂 - 市场谨慎", "Slight Backwardation - Market cautious", "neutral"
        elif ratio > 0.9:
            level, cn, en, signal = "normal", "正常结构 - 市场稳定", "Normal Structure - Market stable", "neutral"
        elif ratio > 0.8:
            level, cn, en, signal = "complacent", "深度正价差 - 市场自满", "Deep Contango - Market complacent", "bullish"
        else:
            level, cn, en, signal = "extreme_complacency", "极度自满 - 警惕反转", "Extreme Complacency - Watch for reversal", "neutral"

        logger.info("VIX Term Structure: ratio=%.3f (%s)", ratio, level)
        return {
            "value": round(ratio, 3), "vix": round(vix_val, 2), "vix3m": round(vix3m_val, 2),
            "as_of": day, "source": "yfinance", "metric": "vix_term",
            "change": change, "level": level, "signal": signal,
            "interpretation": cn, "interpretation_en": en,
        }
    except Exception as exc:
        logger.debug("VIX term unavailable: %s", type(exc).__name__)
        return {}
