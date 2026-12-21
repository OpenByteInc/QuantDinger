"""PDF rendering for AI Copilot research reports."""

import json
import math
import re
from datetime import datetime, timezone
from io import BytesIO
from typing import Any

from app.utils.logger import get_logger

logger = get_logger(__name__)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _plain_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


_EVIDENCE_METADATA_FIELDS = {
    "currency", "source", "period_end", "period_start", "latest_date", "date",
    "period_type", "timestamp", "time", "method", "kind", "name", "description",
    "category", "scope", "symbol", "security_type", "isin",
}
_EVIDENCE_PERCENT_FIELDS = {
    "change_percent", "revenue_growth", "profit_margin", "operating_margin",
    "gross_margin", "dividend_yield", "roe", "holding_ratio_pct",
    "holding_change_pct_1d", "short_percent_of_float_pct",
    "nearest_atm_implied_volatility_pct", "open_interest_change_24h",
    "volume_change_24h", "funding_rate",
}
_EVIDENCE_MONEY_FIELDS = {
    "market_cap", "enterprise_value", "total_revenue", "revenue", "gross_profit",
    "operating_income", "net_income", "operating_cash_flow", "financing_cash_flow",
    "capital_expenditure", "free_cash_flow", "total_assets", "total_liabilities",
    "total_equity", "current_assets", "current_liabilities", "cash", "debt",
    "volume_24h", "open_interest", "exchange_netflow", "stablecoin_netflow",
    "holding_market_value_hkd",
}
_EVIDENCE_PRICE_FIELDS = {
    "price", "current_price", "previous_close", "open", "high", "low", "close",
    "support", "resistance", "swing_low", "swing_high", "pivot", "bb_lower",
    "bb_middle", "bb_upper", "suggested_stop_loss", "suggested_take_profit",
    "target_price_median_hkd", "target_price_median_usd", "target_price_mean_usd",
    "target_price_low_usd", "target_price_high_usd", "target_price_low_hkd",
    "target_price_high_hkd",
}
_EVIDENCE_SHARE_FIELDS = {
    "shares_outstanding", "shares_short", "shares_short_prior_month",
    "holding_change_shares_1d", "holding_shares",
}
_EVIDENCE_CURRENCY_CODES = {
    "USD", "HKD", "CNY", "CNH", "EUR", "GBP", "JPY", "AUD", "CAD",
    "SGD", "KRW", "USDT", "USDC", "BTC", "ETH",
}


def _evidence_token(value: Any) -> str:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(value or ""))
    return re.sub(r"[^a-z0-9%]+", "_", text.lower()).strip("_")


def _evidence_metric_leaf(metric: Any) -> str:
    return _evidence_token(str(metric or "").split(".")[-1])


def _trimmed_number(value: float, *, maximum: int = 8, minimum: int = 0) -> str:
    rendered = f"{value:,.{maximum}f}"
    if maximum:
        rendered = rendered.rstrip("0").rstrip(".")
    if minimum:
        integer, dot, decimal = rendered.partition(".")
        rendered = f"{integer}.{decimal.ljust(minimum, '0')}" if dot else f"{integer}.{'0' * minimum}"
    return rendered


def _format_positive_quote(price: float, market: str) -> str:
    """Format a validated price without rounding a sub-unit quote to zero."""
    if price < 1e-6:
        return f"{price:.6g}"
    if price < 1.0:
        return _trimmed_number(price, maximum=8, minimum=2)
    decimals = 4 if market == "Forex" or price < 10.0 else 2
    return _trimmed_number(price, maximum=decimals, minimum=2)


def _compact_evidence_number(value: float) -> str:
    absolute = abs(value)
    for threshold, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if absolute >= threshold:
            return f"{_trimmed_number(value / threshold, maximum=2)}{suffix}"
    maximum = 8 if absolute and absolute < 0.01 else 6 if absolute < 1 else 4 if absolute < 100 else 2
    return _trimmed_number(value, maximum=maximum)


def _evidence_currency(item: dict) -> str:
    currency = str(item.get("currency") or "").strip().upper()
    if currency:
        return currency
    raw_unit = str(item.get("unit") or "").strip().upper()
    return raw_unit if raw_unit in _EVIDENCE_CURRENCY_CODES else ""


def _format_evidence_observation(item: dict, *, is_zh: bool = False) -> str:
    """Human-readable evidence value; the report artifact keeps the exact raw value."""
    value = item.get("value")
    if value in (None, ""):
        return "—"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, bool):
        return ("是" if value else "否") if is_zh else ("Yes" if value else "No")
    try:
        number = float(value)
    except (TypeError, ValueError):
        # Textual metadata such as dates, provider names and currency codes must
        # never inherit the parent financial statement's currency.
        return str(value)
    if not (number == number and abs(number) != float("inf")):
        return str(value)

    leaf = _evidence_metric_leaf(item.get("metric"))
    unit = _evidence_token(item.get("unit"))
    currency = _evidence_currency(item)
    exact = _trimmed_number(number)
    if leaf in _EVIDENCE_METADATA_FIELDS:
        return exact
    if re.search(r"(^|\.)rsi(\.|$)", str(item.get("metric") or ""), re.IGNORECASE):
        return _compact_evidence_number(number) if abs(number) >= 10000 else exact
    if unit in {"percent", "percentage", "pct", "%"} or leaf in _EVIDENCE_PERCENT_FIELDS or leaf.endswith("_pct"):
        absolute = abs(number)
        maximum = 6 if absolute and absolute < 0.01 else 4 if absolute < 1 else 2
        return f"{_trimmed_number(number, maximum=maximum)}%"
    if unit in {"bps", "basis_points"}:
        return f"{_trimmed_number(number, maximum=2)} {'个基点' if is_zh else 'bps'}"
    if unit == "currency_per_share" or leaf in {"eps", "book_value"}:
        maximum = 6 if abs(number) < 0.01 else 3
        suffix = f"{currency}/{'股' if is_zh else 'share'}" if currency else ("股" if is_zh else "share")
        return f"{_trimmed_number(number, maximum=maximum, minimum=2 if abs(number) >= 1 else 0)} {suffix}"
    if unit in {"multiple", "ratio"} or leaf.endswith("_ratio") or leaf in {"pe_ratio", "pb_ratio", "current_ratio", "quick_ratio", "debt_to_equity", "beta"}:
        return f"{_trimmed_number(number, maximum=3)}×"
    if unit in {"share", "shares"} or leaf in _EVIDENCE_SHARE_FIELDS:
        return f"{_compact_evidence_number(number)} {'股' if is_zh else 'shares'}"
    if unit in {"count", "items"} or leaf.endswith("_count") or leaf == "bar_count":
        count = _compact_evidence_number(number) if abs(number) >= 10000 else _trimmed_number(number, maximum=0)
        return f"{count} {'项' if is_zh else 'items'}"

    unit_is_currency = bool(currency) and unit == currency.lower()
    is_price = leaf in _EVIDENCE_PRICE_FIELDS
    is_money = leaf in _EVIDENCE_MONEY_FIELDS or unit_is_currency or unit == "currency"
    if is_price or is_money:
        if is_money and not is_price and abs(number) >= 1000:
            display = _compact_evidence_number(number)
        elif is_price:
            display = _trimmed_number(number, maximum=6 if abs(number) < 1 else 4, minimum=2)
        else:
            display = _compact_evidence_number(number)
        raw_unit = str(item.get("unit") or "").strip()
        amount_unit = raw_unit if not currency and unit not in {"", "currency", "price", "decimal"} else ""
        suffix = f" {currency}" if currency else f" {amount_unit}" if amount_unit else ""
        return f"{display}{suffix}"
    return _compact_evidence_number(number) if abs(number) >= 10000 else exact


def _format_evidence_provider(value: Any) -> str:
    tokens = list(dict.fromkeys(_evidence_token(item) for item in str(value or "").split("+") if _evidence_token(item)))
    if "yfinance_statements" in tokens:
        tokens = [item for item in tokens if item != "yfinance"]
    labels = {"yfinance": "Yahoo Finance", "yfinance_statements": "Yahoo Finance statements", "finnhub": "Finnhub"}
    return " + ".join(labels.get(item, item.replace("_", " ")) for item in tokens) or "—"

def _has_cjk_text(value: Any) -> bool:
    text = _plain_text(value)
    return bool(re.search(r"[\u2e80-\u9fff\uac00-\ud7af\u3040-\u30ff]", text))


def _professional_report_artifact(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    candidate = value.get("report") or value.get("professional_report") or value
    if not isinstance(candidate, dict):
        return None
    schema = candidate.get("schema_version")
    if schema == "professional_report_v1" or (
        schema == "1.0" and "instrument" in candidate and "decision_profile" in candidate
    ):
        return candidate
    return None


def _report_market_bias(decision: dict, dimensions: list[dict]) -> str:
    explicit = str(decision.get("market_bias") or "").upper()
    if explicit in {"BULLISH", "BEARISH", "NEUTRAL"}:
        return explicit
    raw_score = decision.get("market_bias_score")
    if raw_score is not None:
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            score = 0.0
    else:
        technical = next((item for item in dimensions if item.get("key") == "technical"), {})
        try:
            score = (float(technical.get("score")) - 50.0) * 2.0
        except (TypeError, ValueError):
            score = 0.0
    if score >= 5.0:
        return "BULLISH"
    if score <= -5.0:
        return "BEARISH"
    return "NEUTRAL"


def _professional_pdf_projection(value: dict) -> dict:
    """Project the v1 artifact into the generic PDF layout without legacy input data."""
    report = _professional_report_artifact(value)
    if not report:
        return value
    instrument = report.get("instrument") or {}
    decision = report.get("decision_profile") or {}
    risk = report.get("risk_plan") or {}
    candidate = risk.get("candidate_setup") or {}
    displayed_plan = candidate or risk
    observations = ((report.get("evidence_snapshot") or {}).get("observations") or [])
    observation_by_metric = {
        str(item.get("metric")): item
        for item in observations
        if isinstance(item, dict) and item.get("metric")
    }
    quote = observation_by_metric.get("quote.price") or {}
    change = observation_by_metric.get("quote.changePercent") or {}
    dimensions = [item for item in (report.get("dimensions") or []) if isinstance(item, dict)]
    market_bias = _report_market_bias(decision, dimensions)
    claims = [item for item in (report.get("claims") or []) if isinstance(item, dict)]
    scenarios = [item for item in (report.get("scenarios") or []) if isinstance(item, dict)]
    warnings = list(risk.get("warnings") or [])
    return {
        "market": instrument.get("market"),
        "symbol": instrument.get("canonical_symbol") or instrument.get("symbol"),
        "decision": decision.get("decision") or "HOLD",
        "market_bias": market_bias,
        "market_bias_score": decision.get("market_bias_score"),
        "confidence": decision.get("confidence"),
        "summary": report.get("executive_summary") or decision.get("rationale"),
        "market_data": {
            "current_price": quote.get("value"),
            "change_24h": change.get("value"),
        },
        "trading_plan": {
            "entry_price": displayed_plan.get("entry_price"),
            "stop_loss": displayed_plan.get("stop_loss"),
            "take_profit": displayed_plan.get("take_profit"),
            "risk_reward_ratio": displayed_plan.get("net_risk_reward"),
            "candidate_setup": bool(candidate),
            "rr_warning": any(
                item in {"net_risk_reward_below_one", "candidate_net_risk_reward_below_one"}
                for item in [*warnings, *(candidate.get("warnings") or [])]
            ),
        },
        "scores": {item.get("key", "dimension"): item.get("score") for item in dimensions},
        "detailed_analysis": {
            item.get("key", "dimension"): item.get("narrative")
            for item in dimensions
            if item.get("narrative")
        },
        "trend_outlook": {
            item.get("case", "scenario"): {
                "probability": item.get("probability"),
                "target_price": item.get("target_price"),
                "trigger": item.get("trigger") or item.get("triggers"),
                "invalidation": item.get("invalidation"),
            }
            for item in scenarios
        },
        "reasons": [item.get("text") for item in claims if item.get("kind") in {"thesis", "catalyst"}],
        "risks": [item.get("text") for item in claims if item.get("kind") in {"risk", "counter_argument"}],
        "indicators": {
            item.get("metric"): {
                "value": item.get("value"),
                "source": item.get("source"),
                "as_of": item.get("as_of"),
            }
            for item in observations[:30]
            if isinstance(item, dict) and item.get("metric")
        },
    }


def _register_report_pdf_font(language: str = "", prefer_cjk: bool = False, *, bold: bool = False) -> str:
    from pathlib import Path

    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    language_key = _language_key(language)
    font_name = f"QuantDingerSans_{language_key}_{'cjk' if prefer_cjk else 'standard'}_{'bold' if bold else 'regular'}"
    if font_name in pdfmetrics.getRegisteredFontNames():
        return font_name
    universal_candidates = [
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
    ]
    cjk_candidates = [
        ("C:/Windows/Fonts/msyh.ttc", True),
        ("C:/Windows/Fonts/msyh.ttf", True),
        ("C:/Windows/Fonts/simsun.ttc", True),
        ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", True),
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", True),
        ("/usr/share/fonts/truetype/arphic/uming.ttc", True),
        ("/System/Library/Fonts/PingFang.ttc", True),
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", True),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", True),
    ]
    if language_key == "ko":
        cjk_candidates.insert(0, ("C:/Windows/Fonts/malgun.ttf", True))
    elif language_key == "ja":
        cjk_candidates.insert(0, ("C:/Windows/Fonts/msgothic.ttc", True))
    script_candidates = {
        "ar": [
            ("/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf", False),
            ("/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf", False),
            ("/System/Library/Fonts/GeezaPro.ttc", False),
            ("C:/Windows/Fonts/arial.ttf", False),
        ],
        "th": [
            ("/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf", False),
            ("/System/Library/Fonts/ThonburiUI.ttc", False),
            ("/System/Library/Fonts/Supplemental/Thonburi.ttc", False),
            ("C:/Windows/Fonts/tahoma.ttf", False),
        ],
    }
    candidates = (
        [(path, language_key in {"zh-CN", "zh-TW", "ja", "ko"}) for path in universal_candidates]
        + script_candidates.get(language_key, [])
        + (cjk_candidates if prefer_cjk else [])
        + [
            ("/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", False),
            ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", False),
            ("C:/Windows/Fonts/arial.ttf", False),
        ]
    )
    if bold:
        candidates = [
            ("C:/Windows/Fonts/msyhbd.ttc", True),
        ] if prefer_cjk else [
            (path.replace("-Regular", "-Bold"), False)
            for path, _ in candidates if "-Regular" in path
        ] + [
            ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", False),
            ("C:/Windows/Fonts/arialbd.ttf", False),
        ]
        if language_key == "ko":
            candidates = [("C:/Windows/Fonts/malgunbd.ttf", True)]
        elif language_key == "ja":
            candidates = []
        elif language_key == "th":
            candidates.insert(0, ("C:/Windows/Fonts/tahomabd.ttf", False))
    for path, is_cjk in candidates:
        if prefer_cjk and not is_cjk and path not in universal_candidates:
            continue
        try:
            if Path(path).exists():
                font = TTFont(font_name, path)
                if prefer_cjk:
                    probe = {"ko": 0xD55C, "ja": 0x3042, "zh-TW": 0x81FA}.get(language_key, 0x4E2D)
                    if not font.face.charToGlyph.get(probe):
                        continue
                pdfmetrics.registerFont(font)
                return font_name
        except Exception as e:
            logger.debug(f"Failed to register PDF font {path}: {e}")
    if bold:
        return _register_report_pdf_font(language, prefer_cjk)
    if prefer_cjk:
        # Standard CID fonts rely on the viewer and can produce extractable but invisible text.
        logger.error("No embeddable CJK font found for PDF export. Install fonts-wqy-microhei.")
        raise RuntimeError("pdf_cjk_font_unavailable")
    return "Helvetica"


def _language_key(language: str = "") -> str:
    lang = (language or "").replace("_", "-").lower()
    if lang.startswith("zh-tw") or lang.startswith("zh-hk") or lang.startswith("zh-hant"):
        return "zh-TW"
    if lang.startswith("zh"):
        return "zh-CN"
    for key in ("ja", "ko", "de", "fr", "ru", "ar", "th", "vi"):
        if lang.startswith(key):
            return key
    return "en"


def _outlook_labels(language: str = "") -> dict[str, str]:
    labels = {
        "en": {"BUY": "Buy", "SELL": "Sell", "HOLD": "Wait"},
        "zh-CN": {"BUY": "做多", "SELL": "做空", "HOLD": "观望"},
        "zh-TW": {"BUY": "做多", "SELL": "做空", "HOLD": "觀望"},
        "ja": {"BUY": "買い", "SELL": "売り", "HOLD": "様子見"},
        "ko": {"BUY": "매수", "SELL": "매도", "HOLD": "관망"},
        "de": {"BUY": "Kaufen", "SELL": "Verkaufen", "HOLD": "Abwarten"},
        "fr": {"BUY": "Acheter", "SELL": "Vendre", "HOLD": "Attendre"},
        "ru": {"BUY": "Покупать", "SELL": "Продавать", "HOLD": "Ждать"},
        "ar": {"BUY": "شراء", "SELL": "بيع", "HOLD": "انتظار"},
        "th": {"BUY": "ซื้อ", "SELL": "ขาย", "HOLD": "รอดู"},
        "vi": {"BUY": "Mua", "SELL": "Bán", "HOLD": "Chờ"},
    }
    return labels.get(_language_key(language), labels["en"])


def _market_bias_labels(language: str = "") -> dict[str, str]:
    labels = {
        "en": {"BULLISH": "Bullish", "BEARISH": "Bearish", "NEUTRAL": "Neutral"},
        "zh-CN": {"BULLISH": "偏多", "BEARISH": "偏空", "NEUTRAL": "中性"},
        "zh-TW": {"BULLISH": "偏多", "BEARISH": "偏空", "NEUTRAL": "中性"},
        "ja": {"BULLISH": "強気", "BEARISH": "弱気", "NEUTRAL": "中立"},
        "ko": {"BULLISH": "강세", "BEARISH": "약세", "NEUTRAL": "중립"},
        "de": {"BULLISH": "Bullisch", "BEARISH": "Bärisch", "NEUTRAL": "Neutral"},
        "fr": {"BULLISH": "Haussier", "BEARISH": "Baissier", "NEUTRAL": "Neutre"},
        "ru": {"BULLISH": "Бычий", "BEARISH": "Медвежий", "NEUTRAL": "Нейтральный"},
        "ar": {"BULLISH": "صعودي", "BEARISH": "هبوطي", "NEUTRAL": "محايد"},
        "th": {"BULLISH": "ขาขึ้น", "BEARISH": "ขาลง", "NEUTRAL": "เป็นกลาง"},
        "vi": {"BULLISH": "Tăng giá", "BEARISH": "Giảm giá", "NEUTRAL": "Trung lập"},
    }
    return labels.get(_language_key(language), labels["en"])


def _display_report_code(value: Any, language: str = "") -> str:
    """Turn internal report codes into readable PDF copy."""
    token = _evidence_token(value)
    if not token:
        return ""
    labels = {
        "en": {
            "no_directional_position": "No directional position",
            "risk_reward_below_one": "Risk/reward is below 1.0",
            "insufficient_data": "Insufficient data",
            "decision_ready": "Decision-ready evidence",
            "conditional": "Conditional - review data gaps",
            "insufficient": "Insufficient evidence",
            "available": "Available",
            "bull": "Bull",
            "base": "Base",
            "bear": "Bear",
            "thesis": "Thesis",
            "risk": "Risk",
            "catalyst": "Catalyst",
            "counter_argument": "Counter-argument",
        },
        "zh-CN": {
            "no_directional_position": "当前无方向性仓位",
            "risk_reward_below_one": "风险收益比低于 1.0",
            "insufficient_data": "数据不足",
            "decision_ready": "证据可支持决策",
            "conditional": "有条件可用，需检查数据缺口",
            "insufficient": "证据不足",
            "available": "可用",
            "bull": "乐观",
            "base": "基准",
            "bear": "悲观",
            "thesis": "核心论点",
            "risk": "风险",
            "catalyst": "催化剂",
            "counter_argument": "反方观点",
            "equity_deep_dive_v1": "美股深度投研 v1",
            "hk_equity_deep_dive_v1": "港股深度投研 v1",
            "crypto_market_structure_v1": "加密市场结构研究 v1",
            "fx_macro_relative_value_v1": "外汇宏观相对价值研究 v1",
            "futures_curve_positioning_v1": "期货曲线与持仓研究 v1",
            "price_history": "历史行情",
            "financials": "财务数据",
            "filings": "监管文件",
            "issuer_disclosures": "发行人公告",
            "analyst_expectations": "分析师预期",
            "options_surface": "期权波动率曲面",
            "short_interest": "空头持仓",
            "short_volume": "卖空成交量",
            "ownership": "持仓结构",
            "earnings_transcript": "业绩会纪要",
            "southbound_holdings": "南向持仓",
            "short_selling": "卖空数据",
            "ccass": "CCASS 持仓",
            "spot_market": "现货市场",
            "funding": "资金费率",
            "open_interest": "未平仓量",
            "liquidations": "清算数据",
            "basis": "基差",
            "onchain_flows": "链上资金流",
            "pair_identity": "货币对属性",
            "policy_rates": "政策利率",
            "yield_differential": "利差",
            "positioning": "持仓定位",
            "event_calendar": "事件日历",
            "contract_identity": "合约属性",
            "term_structure": "期限结构",
            "cftc_positioning": "CFTC 持仓",
            "inventory": "库存",
            "seasonality": "季节性",
            "period_return_pct": "样本区间收益",
            "realized_volatility_per_bar_pct": "单周期实现波动率",
            "max_drawdown_pct": "样本最大回撤",
        },
        "zh-TW": {
            "no_directional_position": "目前無方向性部位",
            "risk_reward_below_one": "風險收益比低於 1.0",
            "insufficient_data": "資料不足",
            "decision_ready": "證據可支持決策",
            "conditional": "有條件可用，需檢查資料缺口",
            "insufficient": "證據不足",
            "available": "可用",
        },
    }
    return labels.get(_language_key(language), labels["en"]).get(
        token,
        token.replace("_", " ").strip().capitalize(),
    )


def _report_pdf_labels(language: str = "") -> dict[str, str]:
    labels = {
        "title": "QuantDinger AI Research Report",
        "subtitle": "AI-assisted market analysis for research use only",
        "target": "Target",
        "generated": "Generated",
        "decision": "Outlook",
        "confidence": "Confidence",
        "summary": "Executive Summary",
        "plan": "Trading Plan",
        "scores": "Model Scores",
        "trend": "Trend Outlook",
        "crypto": "Crypto Market Structure",
        "details": "Detailed Analysis",
        "reasons": "Key Reasons",
        "risks": "Risk Notes",
        "indicators": "Technical Indicators",
        "rr_warning": "Risk/reward warning",
        "rr_warning_text": "Potential reward is lower than the planned risk. The target was not stretched to hide this warning.",
        "disclaimer": "This report is generated by AI for research only and is not investment advice.",
    }
    overrides = {
        "zh-CN": {
            "title": "QuantDinger AI 研究报告",
            "subtitle": "AI 辅助市场分析，仅供研究参考",
            "target": "分析标的",
            "generated": "生成时间",
            "decision": "观点",
            "confidence": "置信度",
            "summary": "核心摘要",
            "plan": "交易计划",
            "scores": "模型评分",
            "trend": "趋势展望",
            "crypto": "加密市场结构",
            "details": "详细分析",
            "reasons": "核心理由",
            "risks": "风险提示",
            "indicators": "技术指标",
            "rr_warning": "风险收益警告",
            "rr_warning_text": "潜在收益低于计划风险；系统不会通过拉远止盈来隐藏这一警告。",
            "disclaimer": "本报告由 AI 生成，仅供研究参考，不构成投资建议。",
        },
        "zh-TW": {
            "title": "QuantDinger AI 研究報告",
            "subtitle": "AI 輔助市場分析，僅供研究參考",
            "target": "分析標的",
            "generated": "生成時間",
            "decision": "觀點",
            "confidence": "信心度",
            "summary": "核心摘要",
            "plan": "交易計畫",
            "scores": "模型評分",
            "trend": "趨勢展望",
            "crypto": "加密市場結構",
            "details": "詳細分析",
            "reasons": "核心理由",
            "risks": "風險提示",
            "indicators": "技術指標",
            "rr_warning": "風險收益警告",
            "rr_warning_text": "潛在收益低於計畫風險；系統不會透過拉遠止盈來隱藏此警告。",
            "disclaimer": "本報告由 AI 生成，僅供研究參考，不構成投資建議。",
        },
        "ja": {
            "title": "QuantDinger AI リサーチレポート",
            "subtitle": "AI による市場分析（調査目的のみ）",
            "target": "対象",
            "generated": "作成日時",
            "decision": "見通し",
            "confidence": "信頼度",
            "summary": "要約",
            "plan": "取引計画",
            "scores": "モデル評価",
            "trend": "トレンド見通し",
            "crypto": "暗号資産の市場構造",
            "details": "詳細分析",
            "reasons": "主な根拠",
            "risks": "リスク注意事項",
            "indicators": "テクニカル指標",
            "rr_warning": "リスクリワード警告",
            "rr_warning_text": "期待利益が計画損失を下回っています。この警告を隠すために利確目標を遠ざけることはありません。",
            "disclaimer": "本レポートは AI が調査目的で作成したもので、投資助言ではありません。",
        },
        "ko": {
            "title": "QuantDinger AI 리서치 보고서",
            "subtitle": "연구 목적의 AI 기반 시장 분석",
            "target": "분석 대상",
            "generated": "생성 시각",
            "decision": "전망",
            "confidence": "신뢰도",
            "summary": "핵심 요약",
            "plan": "거래 계획",
            "scores": "모델 점수",
            "trend": "추세 전망",
            "crypto": "암호화폐 시장 구조",
            "details": "상세 분석",
            "reasons": "주요 근거",
            "risks": "위험 참고사항",
            "indicators": "기술적 지표",
            "rr_warning": "손익비 경고",
            "rr_warning_text": "예상 수익이 계획된 위험보다 낮습니다. 이 경고를 감추기 위해 목표가를 임의로 늘리지 않습니다.",
            "disclaimer": "이 보고서는 AI가 연구 목적으로 생성했으며 투자 조언이 아닙니다.",
        },
        "de": {
            "title": "QuantDinger KI-Researchbericht",
            "subtitle": "KI-gestützte Marktanalyse nur zu Forschungszwecken",
            "target": "Instrument",
            "generated": "Erstellt",
            "decision": "Ausblick",
            "confidence": "Konfidenz",
            "summary": "Zusammenfassung",
            "plan": "Handelsplan",
            "scores": "Modellbewertungen",
            "trend": "Trendausblick",
            "crypto": "Kryptomarktstruktur",
            "details": "Detailanalyse",
            "reasons": "Hauptgründe",
            "risks": "Risikohinweise",
            "indicators": "Technische Indikatoren",
            "rr_warning": "Risiko-Rendite-Warnung",
            "rr_warning_text": "Die mögliche Rendite liegt unter dem geplanten Risiko. Das Kursziel wurde nicht künstlich erweitert, um diese Warnung zu verdecken.",
            "disclaimer": "Dieser Bericht wurde von KI zu Forschungszwecken erstellt und ist keine Anlageberatung.",
        },
        "fr": {
            "title": "Rapport de recherche IA QuantDinger",
            "subtitle": "Analyse de marché assistée par IA, à des fins de recherche uniquement",
            "target": "Actif analysé",
            "generated": "Généré le",
            "decision": "Perspective",
            "confidence": "Confiance",
            "summary": "Synthèse",
            "plan": "Plan de trading",
            "scores": "Scores du modèle",
            "trend": "Perspectives de tendance",
            "crypto": "Structure du marché crypto",
            "details": "Analyse détaillée",
            "reasons": "Principaux arguments",
            "risks": "Risques",
            "indicators": "Indicateurs techniques",
            "rr_warning": "Avertissement risque/rendement",
            "rr_warning_text": "Le gain potentiel est inférieur au risque prévu. L’objectif n’a pas été artificiellement éloigné pour masquer cet avertissement.",
            "disclaimer": "Ce rapport est généré par IA à des fins de recherche et ne constitue pas un conseil en investissement.",
        },
        "ru": {
            "title": "Аналитический отчёт QuantDinger AI",
            "subtitle": "Анализ рынка с помощью ИИ только для исследовательских целей",
            "target": "Инструмент",
            "generated": "Создан",
            "decision": "Прогноз",
            "confidence": "Уверенность",
            "summary": "Краткое резюме",
            "plan": "Торговый план",
            "scores": "Оценки модели",
            "trend": "Прогноз тренда",
            "crypto": "Структура крипторынка",
            "details": "Подробный анализ",
            "reasons": "Ключевые причины",
            "risks": "Риски",
            "indicators": "Технические индикаторы",
            "rr_warning": "Предупреждение о риске/доходности",
            "rr_warning_text": "Потенциальная доходность ниже планового риска. Цель не была искусственно отдалена, чтобы скрыть это предупреждение.",
            "disclaimer": "Этот отчёт создан ИИ только для исследований и не является инвестиционной рекомендацией.",
        },
        "ar": {
            "title": "تقرير أبحاث QuantDinger بالذكاء الاصطناعي",
            "subtitle": "تحليل للسوق بمساعدة الذكاء الاصطناعي لأغراض البحث فقط",
            "target": "الأصل محل التحليل",
            "generated": "تاريخ الإنشاء",
            "decision": "التوقعات",
            "confidence": "درجة الثقة",
            "summary": "الملخص التنفيذي",
            "plan": "خطة التداول",
            "scores": "درجات النموذج",
            "trend": "توقعات الاتجاه",
            "crypto": "هيكل سوق العملات الرقمية",
            "details": "التحليل التفصيلي",
            "reasons": "الأسباب الرئيسية",
            "risks": "ملاحظات المخاطر",
            "indicators": "المؤشرات الفنية",
            "rr_warning": "تحذير نسبة المخاطرة إلى العائد",
            "rr_warning_text": "العائد المحتمل أقل من المخاطرة المخطط لها. لم يتم إبعاد هدف الربح بشكل مصطنع لإخفاء هذا التحذير.",
            "disclaimer": "أُنشئ هذا التقرير بالذكاء الاصطناعي لأغراض البحث فقط ولا يُعد نصيحة استثمارية.",
        },
        "th": {
            "title": "รายงานวิจัย QuantDinger AI",
            "subtitle": "การวิเคราะห์ตลาดด้วย AI เพื่อการวิจัยเท่านั้น",
            "target": "สินทรัพย์ที่วิเคราะห์",
            "generated": "สร้างเมื่อ",
            "decision": "มุมมอง",
            "confidence": "ความเชื่อมั่น",
            "summary": "บทสรุป",
            "plan": "แผนการเทรด",
            "scores": "คะแนนโมเดล",
            "trend": "แนวโน้มตลาด",
            "crypto": "โครงสร้างตลาดคริปโท",
            "details": "การวิเคราะห์โดยละเอียด",
            "reasons": "เหตุผลสำคัญ",
            "risks": "ข้อควรระวังด้านความเสี่ยง",
            "indicators": "ตัวชี้วัดทางเทคนิค",
            "rr_warning": "คำเตือนอัตราความเสี่ยงต่อผลตอบแทน",
            "rr_warning_text": "ผลตอบแทนที่เป็นไปได้ต่ำกว่าความเสี่ยงตามแผน ระบบไม่ได้ขยายเป้าหมายกำไรเพื่อซ่อนคำเตือนนี้",
            "disclaimer": "รายงานนี้สร้างโดย AI เพื่อการวิจัยเท่านั้น ไม่ใช่คำแนะนำการลงทุน",
        },
        "vi": {
            "title": "Báo cáo nghiên cứu QuantDinger AI",
            "subtitle": "Phân tích thị trường có hỗ trợ của AI, chỉ dành cho mục đích nghiên cứu",
            "target": "Tài sản phân tích",
            "generated": "Thời gian tạo",
            "decision": "Nhận định",
            "confidence": "Độ tin cậy",
            "summary": "Tóm tắt chính",
            "plan": "Kế hoạch giao dịch",
            "scores": "Điểm mô hình",
            "trend": "Triển vọng xu hướng",
            "crypto": "Cấu trúc thị trường tiền mã hóa",
            "details": "Phân tích chi tiết",
            "reasons": "Lý do chính",
            "risks": "Lưu ý rủi ro",
            "indicators": "Chỉ báo kỹ thuật",
            "rr_warning": "Cảnh báo tỷ lệ rủi ro/lợi nhuận",
            "rr_warning_text": "Lợi nhuận tiềm năng thấp hơn rủi ro dự kiến. Mục tiêu chốt lời không bị kéo xa một cách giả tạo để che giấu cảnh báo này.",
            "disclaimer": "Báo cáo này do AI tạo cho mục đích nghiên cứu và không phải là lời khuyên đầu tư.",
        },
    }
    labels.update(overrides.get(_language_key(language), {}))
    labels["field_trend"] = {
        "en": "Trend", "zh-CN": "趋势", "zh-TW": "趨勢", "ja": "トレンド", "ko": "추세",
        "de": "Trend", "fr": "Tendance", "ru": "Тренд", "ar": "الاتجاه", "th": "แนวโน้ม", "vi": "Xu hướng",
    }.get(_language_key(language), "Trend")
    labels["field_direction"] = {
        "en": "Direction", "zh-CN": "方向", "zh-TW": "方向", "ja": "方向", "ko": "방향",
        "de": "Richtung", "fr": "Direction", "ru": "Направление", "ar": "الاتجاه", "th": "ทิศทาง", "vi": "Hướng",
    }.get(_language_key(language), "Direction")
    labels["field_score"] = {
        "en": "Score", "zh-CN": "评分", "zh-TW": "評分", "ja": "スコア", "ko": "점수",
        "de": "Bewertung", "fr": "Score", "ru": "Оценка", "ar": "الدرجة", "th": "คะแนน", "vi": "Điểm",
    }.get(_language_key(language), "Score")
    labels["field_strength"] = {
        "en": "Strength", "zh-CN": "强度", "zh-TW": "強度", "ja": "強さ", "ko": "강도",
        "de": "Stärke", "fr": "Force", "ru": "Сила", "ar": "القوة", "th": "ความแข็งแกร่ง", "vi": "Độ mạnh",
    }.get(_language_key(language), "Strength")
    labels["field_summary"] = labels["summary"]
    labels["field_value"] = {
        "en": "Value", "zh-CN": "数值", "zh-TW": "數值", "ja": "値", "ko": "값",
        "de": "Wert", "fr": "Valeur", "ru": "Значение", "ar": "القيمة", "th": "ค่า", "vi": "Giá trị",
    }.get(_language_key(language), "Value")
    labels["field_signal"] = {
        "en": "Signal", "zh-CN": "信号", "zh-TW": "訊號", "ja": "シグナル", "ko": "신호",
        "de": "Signal", "fr": "Signal", "ru": "Сигнал", "ar": "الإشارة", "th": "สัญญาณ", "vi": "Tín hiệu",
    }.get(_language_key(language), "Signal")
    extra_labels = {
        "en": ["Current Price", "24h Change", "Entry", "Stop Loss", "Take Profit", "Risk/Reward", "Horizon", "Outlook"],
        "zh-CN": ["当前价格", "24 小时涨跌", "入场价", "止损价", "止盈价", "风险收益比", "周期", "预测"],
        "zh-TW": ["目前價格", "24 小時漲跌", "進場價", "停損價", "停利價", "風險收益比", "週期", "預測"],
        "ja": ["現在価格", "24時間変動", "エントリー", "損切り", "利確", "リスクリワード", "期間", "見通し"],
        "ko": ["현재 가격", "24시간 변동", "진입가", "손절가", "목표가", "손익비", "기간", "전망"],
        "de": ["Aktueller Kurs", "24h-Änderung", "Einstieg", "Stop-Loss", "Kursziel", "Risiko/Rendite", "Zeitraum", "Ausblick"],
        "fr": ["Cours actuel", "Variation sur 24 h", "Entrée", "Stop", "Objectif", "Risque/rendement", "Horizon", "Perspective"],
        "ru": ["Текущая цена", "Изменение за 24 ч", "Вход", "Стоп-лосс", "Цель", "Риск/доходность", "Период", "Прогноз"],
        "ar": ["السعر الحالي", "التغير خلال 24 ساعة", "الدخول", "وقف الخسارة", "جني الأرباح", "المخاطرة/العائد", "الفترة", "التوقعات"],
        "th": ["ราคาปัจจุบัน", "การเปลี่ยนแปลง 24 ชม.", "ราคาเข้า", "จุดตัดขาดทุน", "เป้าหมายกำไร", "ความเสี่ยง/ผลตอบแทน", "กรอบเวลา", "มุมมอง"],
        "vi": ["Giá hiện tại", "Thay đổi 24 giờ", "Điểm vào", "Cắt lỗ", "Chốt lời", "Rủi ro/lợi nhuận", "Khung thời gian", "Nhận định"],
    }.get(_language_key(language))
    (
        labels["current_price"],
        labels["change_24h"],
        labels["entry"],
        labels["stop_loss"],
        labels["take_profit"],
        labels["risk_reward"],
        labels["horizon"],
        labels["outlook"],
    ) = extra_labels
    return labels


def _research_view_labels(language: str) -> dict[str, str]:
    keys = (
        "title", "technical_bias", "action_strength", "short_term", "long_term", "opportunity",
        "bull_case", "bear_case", "trigger", "invalidation", "uncertain",
        "undervalued", "fair", "overvalued", "unknown", "not_applicable",
        "ready", "wait_pullback", "wait_breakout", "wait_rebound", "wait_breakdown", "wait_confirmation", "high_risk",
        "daily_close",
    )
    labels = {
        "en": (
            "Research outlook and conditions", "Technical bias", "Action confidence", "Short term", "3–12 months", "Opportunity",
            "Bull case", "Bear case", "Trigger", "Invalidation", "Uncertain",
            "Undervalued", "Fair value", "Overvalued", "Valuation unknown", "Valuation N/A",
            "Conditions met", "Wait for pullback", "Wait for breakout", "Wait for rebound", "Wait for breakdown", "Await confirmation", "High risk",
            "Analysis uses the {day} closing price. Live quotes were unavailable.",
        ),
        "zh-CN": (
            "投研观点与多空条件", "技术倾向", "动作判断强度", "短期", "中长期 · 3–12 个月", "当前机会",
            "看多条件", "看空条件", "触发", "失效", "方向未明",
            "低估", "估值合理", "高估", "估值待定", "估值不适用",
            "条件已满足", "等待回调", "等待突破", "等待反弹", "等待跌破", "等待确认", "风险较高",
            "本次分析采用 {day} 的收盘价，未使用实时行情。",
        ),
        "zh-TW": (
            "研究觀點與多空條件", "技術傾向", "動作判斷強度", "短期", "中長期 · 3–12 個月", "目前機會",
            "看多條件", "看空條件", "觸發", "失效", "方向未明",
            "低估", "估值合理", "高估", "估值待定", "估值不適用",
            "條件已滿足", "等待回調", "等待突破", "等待反彈", "等待跌破", "等待確認", "風險較高",
            "本次分析採用 {day} 的收盤價，未使用即時行情。",
        ),
        "ja": (
            "調査見通しと売買の条件", "テクニカル傾向", "行動の確信度", "短期", "3～12か月", "現在の機会",
            "強気シナリオ", "弱気シナリオ", "成立条件", "無効化条件", "不透明",
            "割安", "適正", "割高", "評価不明", "評価対象外",
            "条件成立", "押し目待ち", "上抜け待ち", "反発待ち", "下抜け待ち", "確認待ち", "高リスク",
            "リアルタイムの価格が取得できなかったため、{day} の終値を使用しました。",
        ),
        "ko": (
            "투자 관점과 상승·하락 조건", "기술적 방향", "거래 판단 강도", "단기", "3~12개월", "현재 기회",
            "강세 시나리오", "약세 시나리오", "충족 조건", "무효 조건", "불확실",
            "저평가", "적정 가치", "고평가", "평가 불명", "평가 대상 아님",
            "조건 충족", "조정 대기", "돌파 대기", "반등 대기", "하향 이탈 대기", "확인 대기", "고위험",
            "실시간 시세를 확인할 수 없어 {day} 종가를 기준으로 분석했습니다.",
        ),
        "de": (
            "Marktausblick und Bedingungen", "Technische Tendenz", "Handlungssicherheit", "Kurzfristig", "3–12 Monate", "Aktuelle Chance",
            "Bullisches Szenario", "Bärisches Szenario", "Auslöser", "Ungültig ab", "Ungewiss",
            "Unterbewertet", "Fair bewertet", "Überbewertet", "Bewertung offen", "Nicht anwendbar",
            "Bedingungen erfüllt", "Rücksetzer abwarten", "Ausbruch abwarten", "Erholung abwarten", "Bruch nach unten abwarten", "Bestätigung abwarten", "Hohes Risiko",
            "Die Analyse verwendet den Schlusskurs vom {day}. Echtzeitkurse waren nicht verfügbar.",
        ),
        "fr": (
            "Perspectives et conditions", "Tendance technique", "Confiance dans la décision", "Court terme", "3 à 12 mois", "Opportunité",
            "Scénario haussier", "Scénario baissier", "Déclencheur", "Invalidation", "Incertain",
            "Sous-évalué", "Juste valeur", "Surévalué", "Valeur indéterminée", "Sans objet",
            "Conditions réunies", "Attendre un repli", "Attendre une cassure haussière", "Attendre un rebond", "Attendre une cassure baissière", "Attendre confirmation", "Risque élevé",
            "L’analyse utilise le cours de clôture du {day}. Le cours en temps réel était indisponible.",
        ),
        "ru": (
            "Прогноз и условия", "Технический уклон", "Уверенность в решении", "Краткосрочно", "3–12 месяцев", "Возможность",
            "Сценарий роста", "Сценарий снижения", "Условие", "Отмена", "Неопределённо",
            "Недооценён", "Справедливая цена", "Переоценён", "Оценка неизвестна", "Неприменимо",
            "Условия выполнены", "Ждать отката", "Ждать пробоя вверх", "Ждать отскока", "Ждать пробоя вниз", "Ждать подтверждения", "Высокий риск",
            "Анализ основан на цене закрытия за {day}. Котировки в реальном времени были недоступны.",
        ),
        "ar": (
            "الرؤية البحثية وشروطها", "الميل الفني", "الثقة بالقرار", "الأجل القصير", "3–12 شهرًا", "الفرصة الحالية",
            "سيناريو الصعود", "سيناريو الهبوط", "التفعيل", "الإبطال", "غير مؤكد",
            "أقل من القيمة", "قيمة عادلة", "أعلى من القيمة", "تقييم غير معروف", "التقييم غير منطبق",
            "تحققت الشروط", "انتظار التراجع", "انتظار الاختراق", "انتظار الارتداد", "انتظار الكسر", "انتظار التأكيد", "مخاطر مرتفعة",
            "يعتمد التحليل على سعر إغلاق {day} لتعذر الحصول على أسعار لحظية.",
        ),
        "th": (
            "มุมมองและเงื่อนไข", "แนวโน้มทางเทคนิค", "ความมั่นใจในการตัดสินใจ", "ระยะสั้น", "3–12 เดือน", "โอกาสปัจจุบัน",
            "กรณีขาขึ้น", "กรณีขาลง", "เงื่อนไขเริ่มต้น", "เงื่อนไขยกเลิก", "ไม่แน่นอน",
            "ต่ำกว่ามูลค่า", "มูลค่าเหมาะสม", "สูงกว่ามูลค่า", "ยังประเมินไม่ได้", "ไม่เกี่ยวข้อง",
            "ครบเงื่อนไข", "รอย่อตัว", "รอทะลุแนวต้าน", "รอการฟื้นตัว", "รอหลุดแนวรับ", "รอยืนยัน", "ความเสี่ยงสูง",
            "การวิเคราะห์นี้ใช้ราคาปิดวันที่ {day} เนื่องจากไม่มีราคาแบบเรียลไทม์",
        ),
        "vi": (
            "Nhận định và điều kiện", "Xu hướng kỹ thuật", "Độ tin cậy của quyết định", "Ngắn hạn", "3–12 tháng", "Cơ hội hiện tại",
            "Kịch bản tăng", "Kịch bản giảm", "Kích hoạt", "Mất hiệu lực", "Chưa rõ",
            "Định giá thấp", "Giá hợp lý", "Định giá cao", "Chưa xác định", "Không áp dụng",
            "Đủ điều kiện", "Chờ điều chỉnh", "Chờ vượt kháng cự", "Chờ hồi phục", "Chờ thủng hỗ trợ", "Chờ xác nhận", "Rủi ro cao",
            "Phân tích dùng giá đóng cửa ngày {day} do không có giá theo thời gian thực.",
        ),
    }
    return dict(zip(keys, labels[_language_key(language)], strict=True))


def _publication_url(value: Any) -> str:
    """Only allow web links; never interpret a source as an inline PDF action."""
    from urllib.parse import urlsplit

    url = str(value or "").strip()
    if not url or len(url) > 4096 or re.search(r'[\x00-\x20\\<>"\x7f]', url):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname and parsed.username is None and parsed.port in (443, None):
            return url
    except ValueError:
        pass
    return ""


def _published_source_name(value: Any) -> str:
    providers = {
        "sec_edgar": "SEC EDGAR", "yahoo": "Yahoo Finance", "yfinance": "Yahoo Finance",
        "bls": "BLS", "quantdinger": "QuantDinger", "hkex": "HKEX", "hkexnews": "HKEXnews",
        "deribit": "Deribit", "marketdata": "Market Data",
        "yfinance_cn": "Yahoo Finance", "yfinance_derived_from_quarters": "Yahoo Finance",
        "tencent": "Tencent", "tencent_quote": "Tencent", "eastmoney": "Eastmoney",
        "akshare_em": "AKShare", "hkma_open_api": "HKMA", "cninfo": "CNINFO",
        "ticker": "Ticker", "kline": "OHLCV", "cftc": "CFTC", "yahoo_finance": "Yahoo Finance",
        "kline_1d": "OHLCV 1D", "kline_1m": "OHLCV 1m",
    }
    name = str(value or "").strip()
    parts = [part.strip() for part in name.split("+")]
    if parts and all(part.lower() in providers for part in parts):
        return " + ".join(dict.fromkeys(providers[part.lower()] for part in parts))
    return name


def _legacy_publication_sources(evidence: list[dict]) -> list[dict]:
    """Group legacy filing, news and time-series rows without printing their raw payloads."""
    groups = {}
    for row in evidence:
        data = row.get("value") if isinstance(row.get("value"), dict) else {}
        source = _published_source_name(data.get("publisher") or row.get("source"))
        url = _publication_url(row.get("source_url"))
        title = data.get("title") or data.get("form") or source
        if not title:
            continue
        date = str(data.get("filing_date") or data.get("filed") or row.get("as_of") or "")[:10]
        key = url or source
        if key not in groups or (url and groups[key]["title"] == source and title != source):
            groups[key] = {"title": title, "source": source, "date": date, "url": url}
        elif not url:
            groups[key]["date"] = max(date, groups[key]["date"])
    return list(groups.values())


def _arabic_visual_lines(paragraph: Any, bidi: Any) -> list:
    """Apply bidi to each wrapped line while retaining fonts, colors, citations and link targets."""
    from itertools import groupby

    if not paragraph.kind:
        return [
            (space, [bidi.get_display(text, base_dir="R")] if _ARABIC_TEXT.search(text := " ".join(words)) else words)
            for space, words in paragraph.lines
        ]

    lines = []
    for line in paragraph.lines:
        text = "".join(run.text for run in line.words)
        if not _ARABIC_TEXT.search(text):
            lines.append(line)
            continue
        # Carry the originating rich-text run through python-bidi's layout stages.
        state = bidi.get_empty_storage()
        state.update(base_level=1, base_dir="R")
        bidi.get_embedding_levels(text, state)
        runs = (i for i, run in enumerate(line.words) for _ in run.text)
        for char, run_index in zip(state["chars"], runs, strict=True):
            char["run"] = run_index
        # Keep Western dates, signed returns, ticker codes and citations in their original order.
        for match in re.finditer(r"\[[0-9]+\]|[+−-]?[0-9]+[%×]?", text):
            for char in state["chars"][match.start():match.end()]:
                char["type"] = "L"
        bidi.explicit_embed_and_overrides(state)
        bidi.resolve_weak_types(state)
        bidi.resolve_neutral_types(state, False)
        bidi.resolve_implicit_levels(state, False)
        bidi.reorder_resolved_levels(state, False)
        bidi.apply_mirroring(state, False)
        visual = [run for run in line.words if not run.text]
        for i, chars in groupby(state["chars"], key=lambda char: char["run"]):
            visual.append(line.words[i].clone(text="".join(char["ch"] for char in chars)))
        lines.append(line.clone(words=visual))
    return lines


_ARABIC_TEXT = re.compile(r"[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff\ufb50-\ufdff\ufe70-\ufeff]+")


def _build_professional_report_pdf(report: dict, target: dict | None, language: str) -> bytes:
    """Lay out a saved research note or its original v1 analysis without fetching data."""
    from xml.sax.saxutils import escape, quoteattr
    from zoneinfo import ZoneInfo

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import (
        Flowable, KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    )

    from app.research.fundamentals import finite_number
    from app.services.ai_report_pdf_i18n import publication_labels

    lang = _language_key(language)
    is_zh = lang in {"zh-CN", "zh-TW"}
    is_cjk = is_zh or lang in {"ja", "ko"}
    bidi = reshape = None
    if lang == "ar":
        try:
            from arabic_reshaper import reshape
            from bidi import algorithm as bidi
        except ImportError:
            # Older installations can still open and export stored reports during an upgrade.
            bidi = reshape = None
    copy = publication_labels(lang)
    labels = _research_view_labels(language)
    generic = _report_pdf_labels(language)
    target = target or {}
    instrument = report.get("instrument") or {}
    decision = report.get("decision_profile") or {}
    snapshot = report.get("evidence_snapshot") or {}
    evidence = [row for row in snapshot.get("observations") or [] if isinstance(row, dict)]
    research = report.get("research_intelligence") or {}
    chart = report.get("price_chart") or {}
    view = report.get("research_view")
    view = view if isinstance(view, dict) else {}
    note = report.get("research_note")
    note = note if isinstance(note, dict) else {}
    sections = [
        row for row in note.get("sections") or []
        if isinstance(row, dict) and isinstance(row.get("paragraphs"), list)
        and any(isinstance(p, str) and p.strip() for p in row["paragraphs"])
    ]
    has_note = bool(sections or note.get("standfirst"))
    methodology = report.get("methodology") or {}
    symbol = str(instrument.get("canonical_symbol") or instrument.get("symbol") or target.get("symbol") or "")
    name = str(instrument.get("name") or target.get("name") or symbol)
    market = str(instrument.get("market") or target.get("market") or "")
    currency = str(instrument.get("quote_currency") or "").upper()
    headline = str(note.get("headline") or name or generic["title"]).strip()
    summary = note.get("standfirst") if has_note else report.get("executive_summary") or decision.get("rationale")

    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=15 * mm, rightMargin=15 * mm,
        topMargin=22 * mm, bottomMargin=19 * mm,
        title=" · ".join(dict.fromkeys(filter(None, [symbol, headline]))),
        author="QuantDinger Research", subject=generic["title"],
    )
    # SimpleDocTemplate adds 6 pt of padding on each side of its frame.
    width = doc.width - 12
    left, right = doc.leftMargin + 6, doc.leftMargin + 6 + width
    navy = colors.HexColor("#112840")
    teal = colors.HexColor("#007A73")
    ink = colors.HexColor("#203449")
    grey = colors.HexColor("#53697B")
    rule = colors.HexColor("#CCD8DE")
    gold = colors.HexColor("#AC6F2D")
    red = colors.HexColor("#AE4F48")
    chart_colors = [navy, gold, colors.HexColor("#5D70A2")]
    regular = _register_report_pdf_font(language, is_cjk)
    strong = _register_report_pdf_font(language, is_cjk, bold=True)
    latin = _register_report_pdf_font("en") if lang in {"ar", "th"} else regular
    body = ParagraphStyle(
        "Body", fontName=regular, fontSize=10.5, leading=17 if is_cjk else 15.6,
        textColor=ink, alignment=TA_RIGHT if lang == "ar" else TA_LEFT,
        wordWrap="CJK" if is_cjk else "RTL" if lang == "ar" and not bidi else None,
        spaceAfter=6, allowWidows=0, allowOrphans=0,
    )
    title = ParagraphStyle(
        "Title", parent=body, fontName=strong, fontSize=23 if is_cjk else 26,
        leading=31, textColor=navy, spaceBefore=4, spaceAfter=8, keepWithNext=True,
    )
    lead = ParagraphStyle("Lead", parent=body, fontSize=12, leading=19, textColor=navy, spaceAfter=9)
    heading = ParagraphStyle(
        "Heading", parent=body, fontName=strong, fontSize=14, leading=19, textColor=navy,
        spaceBefore=13, spaceAfter=6, keepWithNext=True,
    )
    caption = ParagraphStyle("Caption", parent=body, fontSize=8.5, leading=12, textColor=grey, spaceAfter=0)
    kicker = ParagraphStyle("Kicker", parent=caption, fontName=strong, fontSize=9, textColor=teal, spaceAfter=3)
    table_body = ParagraphStyle("Cell", parent=body, fontSize=9.2, leading=13.5, spaceAfter=0, allowWidows=1)
    table_head = ParagraphStyle("Column", parent=caption, fontName=strong, textColor=navy)
    metric = ParagraphStyle("Value", parent=body, fontName=strong, fontSize=12.2, leading=16, textColor=navy, spaceAfter=0)
    source_style = ParagraphStyle("Source", parent=table_body, leftIndent=26, firstLineIndent=-26, spaceAfter=5)

    class PrintParagraph(Paragraph):
        def draw(self) -> None:
            if bidi:
                lines = self.blPara.lines
                self.blPara.lines = _arabic_visual_lines(self.blPara, bidi)
                try:
                    super().draw()
                finally:
                    self.blPara.lines = lines
                return
            # Some CJK families ship a single weight. Stroke the same text once to retain searchability.
            if self.style.fontName == regular == strong and self.style in (heading, title, metric, table_head, kicker):
                self.canv.saveState()
                self.canv.setLineWidth(self.style.fontSize * 0.023)
                self.canv.setStrokeColor(self.style.textColor)
                self.canv.addLiteral("2 Tr")
                super().draw()
                self.canv.restoreState()
            else:
                super().draw()

    def mixed_text(text: str) -> str:
        if not _has_cjk_text(text):
            return escape(text)
        font = _register_report_pdf_font(language, True)
        return "".join(
            f'<font name="{font}">{escape(part)}</font>' if i % 2 else escape(part)
            for i, part in enumerate(re.split(r"([\u2e80-\u9fff\uac00-\ud7af\uff01-\uffef]+)", text))
        )

    def esc(value: Any) -> str:
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", _plain_text(value)).strip()
        if lang in {"ar", "th"}:
            # The report and source titles may use a different script from the export locale.
            if reshape:
                text = reshape(re.sub(r"[\u202a-\u202e\u2066-\u2069]", "", text))
            pattern = _ARABIC_TEXT.pattern if lang == "ar" else r"[\u0e00-\u0e7f]+"
            parts = re.split(f"({pattern})", text)
            for i, part in enumerate(parts):
                parts[i] = escape(part)
                if i % 2 == 0 and part.strip():
                    parts[i] = f'<font name="{latin}">{mixed_text(part)}</font>'
            return "".join(parts).replace("\n", "<br/>")
        return (escape(text) if is_cjk else mixed_text(text)).replace("\n", "<br/>")

    def html_paragraph(text: str, style: ParagraphStyle) -> Paragraph:
        if style is title and lang == "en" and text.isascii():
            style = ParagraphStyle("SerifTitle", parent=style, fontName="Times-Bold")
        return PrintParagraph(text, style)

    def para(value: Any, style: ParagraphStyle = body) -> Paragraph:
        return html_paragraph(esc(value), style)

    def stamp(value: Any) -> str:
        text = str(value or "").strip()
        if "T" in text:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
                if parsed.tzinfo:
                    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            except ValueError:
                pass
        return text[:19].replace("T", " ")

    def price_text(value: Any, unit: str = "") -> str:
        n = finite_number(value)
        if n is None or n <= 0:
            return ""
        return f"{_format_positive_quote(n, market)} {unit}".strip()

    def draw_page(canvas: Any, document: Any) -> None:
        canvas.saveState()
        baseline = A4[1] - 38
        canvas.setFillColor(navy)
        canvas.setFont("Times-Bold", 18)
        canvas.drawString(left, baseline, "QuantDinger")
        x = left + canvas.stringWidth("QuantDinger", "Times-Bold", 18) + 9
        brand = canvas.beginText(x, baseline + 1)
        brand.setFont("Helvetica-Bold", 8.5)
        brand.setFillColor(teal)
        brand.setCharSpace(1.5)
        brand.textOut("RESEARCH")
        brand.setCharSpace(0)
        canvas.drawText(brand)
        date = stamp(report.get("generated_at") or report.get("as_of"))[:10]
        date_line = "   /   ".join(filter(None, [symbol[:30] if document.page > 1 else "", date]))
        canvas.setFillColor(navy)
        canvas.setFont(latin, 9)
        canvas.drawRightString(right, baseline + 1, date_line)
        canvas.setStrokeColor(navy)
        canvas.setLineWidth(1.1)
        canvas.line(left, baseline - 11, right, baseline - 11)
        canvas.setStrokeColor(teal)
        canvas.setLineWidth(2.4)
        canvas.line(left, baseline - 11, left + 55, baseline - 11)
        canvas.setStrokeColor(rule)
        canvas.setLineWidth(0.6)
        canvas.line(left, 43, right, 43)
        notice = para(generic["disclaimer"], caption)
        _, h = notice.wrap(width - 38, 38)
        notice.drawOn(canvas, left, 36 - h)
        canvas.setFont("Helvetica-Bold", 10)
        canvas.setFillColor(teal)
        canvas.drawRightString(right, 25, f"{document.page:02d}")
        canvas.restoreState()

    story: list[Any] = []

    def table(rows: list, proportions: list, *, header: bool = False, padding: float = 6) -> Table:
        if lang == "ar":
            rows = [row[::-1] for row in rows]
            proportions = proportions[::-1]
        grid = LongTable(
            rows, colWidths=[width * part / sum(proportions) for part in proportions],
            repeatRows=int(header), splitInRow=1, hAlign="LEFT",
        )
        grid.setStyle(TableStyle([
            ("LINEABOVE", (0, 0), (-1, 0), 0.7, navy if header else rule),
            ("LINEBELOW", (0, 0), (-1, -1), 0.45, rule),
            ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (0, -1), 0), ("RIGHTPADDING", (-1, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), padding), ("BOTTOMPADDING", (0, 0), (-1, -1), padding),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return grid

    def fact_line(items: list[tuple[str, str]]) -> None:
        facts = [[para(key, caption), para(value, metric)] for key, value in items if value]
        if facts:
            story.append(table([facts], [1] * len(facts)))

    try:
        exchange_zone = ZoneInfo(str(instrument.get("timezone") or "UTC"))
    except (KeyError, ValueError):
        exchange_zone = timezone.utc

    def session_date(item: dict) -> str:
        text = str(item.get("session") or item.get("timestamp") or "")
        try:
            point = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if point.tzinfo:
                return point.astimezone(exchange_zone).date().isoformat()
        except (ValueError, OverflowError):
            pass
        return text[:10]

    bars = []
    for item in chart.get("bars") or []:
        if not isinstance(item, dict):
            continue
        values = {key: finite_number(item.get(key)) for key in ("open", "high", "low", "close")}
        if any(value is None or value <= 0 for value in values.values()):
            continue
        if values["high"] != max(values.values()) or values["low"] != min(values.values()):
            continue
        bars.append({**values, "volume": finite_number(item.get("volume")), "date": session_date(item)})
    periods = [
        p for p in chart.get("moving_average_periods") or [] if isinstance(p, int) and 1 < p < len(bars)
    ][:len(chart_colors)]
    levels = [
        (key, value, color) for key, color in (("support", teal), ("resistance", red))
        if (value := finite_number(chart.get(key))) is not None and value > 0
    ]

    class CandlestickChart(Flowable):
        def __init__(self) -> None:
            super().__init__()
            self.width, self.height = width, 163

        def draw(self) -> None:
            canvas = self.canv
            max_volume = max(item["volume"] or 0 for item in bars)
            bottom = 42 if max_volume > 0 else 21
            top = self.height - 8
            prices = [item[key] for item in bars for key in ("low", "high")] + [n for _, n, _ in levels]
            low, high = min(prices), max(prices)
            margin = max((high - low) * 0.08, abs(high) * 0.002)
            low = max(0, low - margin)
            span = high + margin - low
            digits = min(10, max(0, 1 - math.floor(math.log10(span / 4))))
            ticks = [_trimmed_number(low + span * i / 4, maximum=digits) for i in range(5)]
            edge = width - max(canvas.stringWidth(text, "Helvetica", 8) for text in ticks) - 10
            step = edge / len(bars)
            candle = min(6, step * 0.56)

            def x_at(index: int) -> float:
                return step * (index + 0.5)

            def y_at(value: float) -> float:
                return bottom + (value - low) / span * (top - bottom)

            canvas.setFont("Helvetica", 8)
            for i, text in enumerate(ticks):
                y = bottom + i * (top - bottom) / 4
                canvas.setStrokeColor(rule)
                canvas.setLineWidth(0.38)
                canvas.line(0, y, edge, y)
                canvas.setFillColor(grey)
                canvas.drawRightString(width, y - 2, text)
            for _, value, color in levels:
                canvas.setStrokeColor(color)
                canvas.setDash(3, 2)
                canvas.setLineWidth(0.65)
                canvas.line(0, y_at(value), edge, y_at(value))
                canvas.setDash()

            for index, item in enumerate(bars):
                rising = item["close"] >= item["open"]
                color = teal if rising else red
                x = x_at(index)
                canvas.setStrokeColor(color)
                canvas.setFillColor(colors.white if rising else color)
                canvas.setLineWidth(0.7)
                canvas.line(x, y_at(item["low"]), x, y_at(item["high"]))
                y = y_at(min(item["open"], item["close"]))
                height = max(abs(y_at(item["close"]) - y_at(item["open"])), 0.65)
                canvas.rect(x - candle / 2, y, candle, height, fill=1, stroke=1)
                volume = item["volume"] or 0
                if max_volume > 0 and volume > 0:
                    canvas.setFillColor(colors.HexColor("#99C7C1" if rising else "#DEB3AD"))
                    canvas.rect(x - candle / 2, 17, candle, volume / max_volume * 19, fill=1, stroke=0)

            for period, color in zip(periods, chart_colors):
                path = canvas.beginPath()
                for index in range(period - 1, len(bars)):
                    average = sum(item["close"] for item in bars[index - period + 1:index + 1]) / period
                    point = (x_at(index), y_at(average))
                    if index == period - 1:
                        path.moveTo(*point)
                    else:
                        path.lineTo(*point)
                canvas.setStrokeColor(color)
                canvas.setLineWidth(0.95)
                canvas.drawPath(path)

            canvas.setFillColor(grey)
            canvas.drawString(0, 2, bars[0]["date"])
            if len(bars) >= 12:
                for i in range(1, 4):
                    index = round(i * (len(bars) - 1) / 4)
                    canvas.drawCentredString(x_at(index), 2, bars[index]["date"])
            canvas.drawRightString(edge, 2, bars[-1]["date"])

    identity = "   /   ".join(dict.fromkeys(
        value for value in (copy.get(market, market), symbol, name) if value and value != headline
    ))
    if identity:
        story.append(para(identity, kicker))
    display_title = headline
    if is_cjk and stringWidth(headline, strong, title.fontSize) > width:
        # Prefer a balanced line break between clauses over separating a word at the right edge.
        boundaries = [m.end() for m in re.finditer(r"[，。！？、：,!?](?=.)", headline)]
        if boundaries:
            split = min(boundaries, key=lambda pos: abs(pos - len(headline) / 2))
            lines = [headline[:split], headline[split:].strip()]
            size = min(title.fontSize, (width - 1) / max(stringWidth(line, strong, 1) for line in lines))
            if size >= 18:
                title.fontSize, title.leading = size, size * 1.34
                display_title = "\n".join(lines)
    headline_paragraph = para(display_title, title)
    if not is_cjk:
        measured = sum(stringWidth(f.text, f.fontName, f.fontSize) for f in headline_paragraph.frags)
        if width < measured < width * 1.22:
            size = title.fontSize * (width - 1) / measured
            title.fontSize, title.leading = size, size * 1.25
            headline_paragraph = para(display_title, title)
    story.append(headline_paragraph)
    if methodology.get("note_incomplete") is True:
        story.extend([para(copy["partial"], ParagraphStyle("Partial", parent=table_head, textColor=red)), Spacer(1, 6)])
    if summary and summary != headline:
        story.append(para(summary, lead))

    collection = snapshot.get("collection") or {}
    equity = collection.get("equity") if isinstance(collection, dict) else None
    price = equity.get("price") if isinstance(equity, dict) else None
    quote = next((row for row in evidence if row.get("metric") == "quote.price"), {})
    display_price = price_text(quote.get("value"), currency or quote.get("currency") or "")
    if not display_price:
        display_price = price_text(price.get("price") if isinstance(price, dict) else price, currency)
    as_of = stamp(report.get("as_of"))
    meta = [f"{copy['as_of']}  {as_of}"] if as_of else []
    if isinstance(price, dict) and price.get("basis") == "daily_close":
        meta.append(labels["daily_close"].format(day=equity.get("last_session") or "-"))
    if meta:
        story.extend([para("   /   ".join(meta), caption), Spacer(1, 8)])

    directions = _market_bias_labels(language)
    trade = str(decision.get("decision") or "").upper()
    action = _outlook_labels(language).get(trade, trade)
    confidence = finite_number(decision.get("confidence"))
    facts = [(copy["quote"], display_price)]
    if not display_price and bars:
        facts = [(" · ".join(filter(None, [copy["close"], bars[-1]["date"]])), price_text(bars[-1]["close"], currency))]
    outlook_rows = []
    for key in ("short_term", "long_term", "opportunity"):
        item = view.get(key)
        if not isinstance(item, dict) or not item.get("rationale"):
            continue
        label = labels[key]
        if key == "short_term" and (horizon := chart.get("timeframe") or decision.get("horizon")):
            label = f"{label} · {horizon}"
        assessment = labels.get(str(item.get("status")), "") if key == "opportunity" else (
            directions.get(str(item.get("direction")).upper(), labels["uncertain"])
        )
        if has_note and assessment:
            facts.append((label, assessment))
        if key == "long_term" and (valuation := labels.get(str(item.get("valuation")))):
            assessment += " · " + valuation
        outlook_rows.append([[para(label, caption), para(assessment, table_head)], para(item["rationale"], table_body)])
    if not has_note and decision.get("market_bias"):
        bias = str(decision["market_bias"]).upper()
        facts.append((labels["technical_bias"], directions.get(bias, bias)))
    if action and (not has_note or methodology.get("action_supplied") is True):
        facts.append((copy["trade"], action))
        if confidence is not None and (not has_note or methodology.get("action_confidence_supplied") is True):
            facts.append((labels["action_strength"], f"{confidence:.0f}%"))
    fact_line(facts)

    if len(bars) >= 2:
        caption_parts = [copy["chart"], currency, str(chart.get("timeframe") or ""), f"{len(bars)} {copy['bars']}"]
        chart_title = esc("   /   ".join(value for value in caption_parts if value))
        legends = [(f"MA{period}", color) for period, color in zip(periods, chart_colors)]
        legends.extend((f"{copy[key]} {price_text(n)}", color) for key, n, color in levels)
        legend = " &nbsp; ".join(
            f'<font color="#{color.hexval()[2:]}">{esc(text)}</font>' for text, color in legends
        )
        story.append(KeepTogether([
            Spacer(1, 12), html_paragraph(chart_title + " &nbsp; &nbsp; " + legend, table_head),
            Spacer(1, 4), CandlestickChart(),
        ]))

    sections_seen = set()
    sources, ref_numbers = [], {}
    for item in note.get("sources") or []:
        if not isinstance(item, dict):
            continue
        source_id = str(item.get("id") or "").strip()
        if not source_id or source_id in ref_numbers or not (item.get("title") or item.get("source")):
            continue
        sources.append(item)
        ref_numbers[source_id] = len(sources)

    for section_index, section in enumerate(sections, 1):
        section_title = str(section.get("title") or "").strip()
        refs = dict.fromkeys(
            ref_numbers[ref] for ref in section.get("evidence_refs") or []
            if isinstance(ref, str) and ref in ref_numbers
        )
        citations = " ".join(f'<link href="#ref{number}">[{number}]</link>' for number in refs)
        cite = f' &nbsp; <font name="Helvetica" size="8" color="#007A73">{citations}</font>' if citations else ""
        if section_title and section_title != headline:
            marker = f'<font name="Helvetica-Bold" color="#007A73" size="10">{section_index:02d}</font>'
            story.append(html_paragraph(f"{marker} &nbsp; {esc(section_title)}{cite}", heading))
            cite = ""
        paragraphs = [p.strip() for p in section["paragraphs"] if isinstance(p, str) and p.strip()]
        for i, text in enumerate(paragraphs):
            sections_seen.add(text)
            if cite and i == len(paragraphs) - 1:
                story.append(html_paragraph(esc(text) + cite, body))
            else:
                story.append(para(text))

    if outlook_rows:
        story.extend([para(labels["title"], heading), table(outlook_rows, [26, 74])])

    for item in evidence:
        opt = item.get("value")
        if item.get("metric") != "options.snapshot" or not isinstance(opt, dict):
            continue
        move = finite_number(opt.get("implied_move_pct"))
        low, high = (finite_number(opt.get(k)) for k in ("implied_low", "implied_high"))
        if not opt.get("expiry"):
            continue
        metrics = [(copy["expiry"], opt["expiry"])]
        if opt.get("scope") != "positioning_only":
            if move is None or low is None or high is None:
                continue
            unit = opt.get("spot_currency") or currency
            band = f"{price_text(low) if low else '0'} – {price_text(high, unit)}  (±{move:.2f}%)"
            metrics.append((copy["implied_range"], band))
            for key, label in (("nearest_atm_implied_volatility_pct", "ATM IV"), ("iv_30d_pct", "IV · 30D")):
                value = finite_number(opt.get(key))
                if value is not None:
                    metrics.append((label, f"{value:.2f}%"))
            pct = finite_number(opt.get("iv_percentile_1y"))
            if pct is not None:
                metrics.append((copy["iv_percentile"], f"{pct:.1f}%  /  {opt.get('iv_history_days')} {copy['days']}"))
        for key, label in (("put_call_volume_ratio", "Put/Call · Vol."), ("put_call_open_interest_ratio", "Put/Call · OI")):
            value = finite_number(opt.get(key))
            if value is not None:
                delay = finite_number(opt.get("open_interest_delay_hours")) if key == "put_call_open_interest_ratio" else 0
                metrics.append((label, f"{value:.2f}" + (f"  (T−{delay:g}h)" if delay else "")))
        skew = finite_number(opt.get("downside_skew_pct_points"))
        if skew is not None and opt.get("scope") != "positioning_only":
            metrics.append(("IV (Put − Call)", f"{skew:+.2f} pp"))
        if len(metrics) == 1:
            continue
        metrics.append((copy["provider"], f"{_published_source_name(item.get('source'))}  ·  {stamp(item.get('as_of'))}"))
        story.append(KeepTogether([para(copy["options"], heading),
                                   table([[para(k, table_head), para(v, table_body)] for k, v in metrics], [38, 62])]))
        break

    if not has_note:
        dimension_names = {**copy, "technical": generic["indicators"]}
        for item in report.get("dimensions") or []:
            if not isinstance(item, dict) or not item.get("narrative"):
                continue
            key = str(item.get("key") or "")
            title_text = dimension_names.get(key) or _display_report_code(key, language) or generic["details"]
            story.extend([para(title_text, heading), para(item["narrative"])])
            sections_seen.add(item["narrative"])

        brief = research.get("research_brief") or {}
        brief_rows = []
        for item in [brief.get("core_thesis"), brief.get("variant_view"), *(brief.get("catalysts") or []),
                     *(report.get("claims") or [])]:
            if not isinstance(item, dict) or not item.get("text"):
                continue
            text = str(item["text"]).strip()
            if text in sections_seen or text == summary:
                continue
            sections_seen.add(text)
            kind = _display_report_code(item.get("kind") or "thesis", language)
            brief_rows.append([para(kind, table_head), para(text, table_body)])
        if brief_rows:
            story.extend([para(generic["reasons"], heading), table(brief_rows, [21, 79])])

    scenarios = [
        dict(item) for item in report.get("scenarios") or []
        if isinstance(item, dict) and (not has_note or item.get("evidence_refs"))
    ]
    for side in ("bull", "bear"):
        case = view.get(f"{side}_case")
        if not isinstance(case, dict) or not case.get("trigger") or not case.get("invalidation"):
            continue
        existing = next((item for item in scenarios if item.get("case") == side), None)
        if existing is None:
            existing = {"case": side}
            scenarios.append(existing)
        existing.update(trigger=case["trigger"], invalidation=case["invalidation"])
    if scenarios:
        columns = {"case": 16, "weight": 10, "target": 14, "trigger": 34, "invalidation": 29}
        if not any(finite_number(row.get("probability")) is not None for row in scenarios):
            del columns["weight"]
        if not any(price_text(row.get("target_price")) for row in scenarios):
            del columns["target"]
        if not any(row.get("invalidation") for row in scenarios):
            del columns["invalidation"]
        case_rows = [[para(labels.get(key) or copy[key], table_head) for key in columns]]
        for row in scenarios:
            name = str(row.get("case") or "")
            unit = str(row.get("currency") or currency)
            probability = finite_number(row.get("probability"))
            invalid = row.get("invalidation")
            trigger = row.get("trigger") or row.get("triggers") or row.get("thesis") or ""
            values = {
                "case": labels.get(f"{name}_case") or _display_report_code(name, language),
                "weight": f"{probability * 100:.0f}%" if probability is not None else "",
                "target": price_text(row.get("target_price"), unit),
                "trigger": " · ".join(map(str, trigger)) if isinstance(trigger, list) else trigger,
                "invalidation": price_text(invalid, unit) if isinstance(invalid, (float, int)) else invalid,
            }
            case_rows.append([para(values[key] or "-", table_head if key == "case" else table_body) for key in columns])
        story.extend([para(copy["cases"], heading), table(case_rows, list(columns.values()), header=True)])

    if not has_note:
        for item in (research.get("research_brief") or {}).get("watch_items") or []:
            if not isinstance(item, dict) or not item.get("text") or item["text"] in sections_seen:
                continue
            if any(item["text"] == row.get("trigger") and item.get("invalidation") == row.get("invalidation") for row in scenarios):
                continue
            text = item["text"]
            if item.get("invalidation"):
                text = f"{text} · {labels['invalidation']} {item['invalidation']}"
            story.append(para(text, table_body))

    risk = report.get("risk_plan") or {}
    candidate = risk.get("candidate_setup") or {}
    plan = candidate or risk
    plan_prices = [(generic[key], price_text(plan.get(field), currency)) for key, field in (
        ("entry", "entry_price"), ("stop_loss", "stop_loss"), ("take_profit", "take_profit"),
    )]
    if any(value for _, value in plan_prices):
        rr = finite_number(plan.get("net_risk_reward"))
        if rr is not None:
            plan_prices.append((generic["risk_reward"], f"{rr:.2f}"))
        risk_heading = copy["candidate"] if candidate else generic["plan"]
        direction = _outlook_labels(language).get(str(candidate.get("direction") or "").upper())
        story.append(para("   /   ".join(filter(None, [risk_heading, direction])), heading))
        fact_line(plan_prices)
        limits = [copy.get(item) or _display_report_code(item, language)
                  for item in [*(risk.get("warnings") or []), *(candidate.get("warnings") or [])]]
        limits.extend(str(item).strip() for item in risk.get("invalidation_conditions") or [])
        details = " · ".join(dict.fromkeys(filter(None, limits)))
        if details:
            story.extend([Spacer(1, 4), para(details, caption)])

    quality = report.get("data_quality") or {}
    limitations = []
    if not has_note:
        limitations.extend(quality.get("missing_metrics") or [])
        limitations.extend((report.get("market_features") or {}).get("missing_capabilities") or [])
        limitations.extend(item for item in report.get("warnings") or [] if item in {
            "stale_data", "news_content_limited", "financial_statements_unavailable", "insufficient_coverage",
        })
    if limitations:
        details = dict.fromkeys(copy.get(item) or _display_report_code(item, language) for item in limitations)
        story.extend([para(copy["limitations"], heading), para(" · ".join(details), table_body)])

    if not sources and not has_note and any(isinstance(row.get("value"), (dict, list)) for row in evidence):
        sources = _legacy_publication_sources(evidence)
    if sources:
        bibliography = [para(copy["sources"], heading)]
        source_rows = []
        for index, item in enumerate(sources, 1):
            provider = str(item.get("source") or "")
            source_name = _published_source_name(provider)
            source_title = _published_source_name(item.get("title")) or source_name
            topic, _, suffix = source_title.rpartition(" · ")
            if topic and _published_source_name(suffix) == source_name:
                source_title = topic
            url = _publication_url(item.get("url"))
            text = esc(source_title)
            if url:
                text = f'<link href={quoteattr(url)} color="#007A73">{text}</link>'
            marker = f'<a name="ref{index}"/><font name="Helvetica-Bold" size="8">[{index}]</font>'
            if len(sources) >= 7:
                source_rows.append([
                    html_paragraph(marker, caption), html_paragraph(text, table_body),
                    para(source_name if source_name != source_title else "", caption),
                    para(stamp(item.get("date"))[:10], caption),
                ])
                continue
            info = "   /   ".join(filter(None, [
                source_name if source_name != source_title else "", stamp(item.get("date"))[:10],
            ]))
            suffix = f' &nbsp; <font color="#53697B" size="8">{esc(info)}</font>' if info else ""
            bibliography.append(html_paragraph(
                f'{marker} &nbsp; {text}{suffix}', source_style,
            ))
        if source_rows:
            header = [para(value, table_head) for value in ("", copy["reference"], copy["provider"], copy["date"])]
            bibliography.append(table([header, *source_rows], [6, 59, 20, 15], header=True, padding=3))
        story.append(KeepTogether(bibliography))
    elif evidence and not has_note:
        # Legacy snapshots have no bibliography. Prefer their explicitly cited observations.
        linked = {
            ref for item in [*(report.get("claims") or []), *(report.get("dimensions") or []), *scenarios]
            if isinstance(item, dict) for ref in item.get("evidence_refs") or [] if isinstance(ref, str)
        }
        cited = [item for item in evidence if item.get("evidence_id") in linked]
        evidence_rows = [[para(copy[key], table_head) for key in ("metric", "observed", "provider", "date")]]
        for item in cited or evidence:
            label = str(item.get("metric") or "").split(".")[-1].replace("_", " ")
            evidence_rows.append([
                para(label, caption), para(_format_evidence_observation(item, is_zh=is_zh), caption),
                para(_format_evidence_provider(item.get("source")), caption), para(stamp(item.get("as_of"))[:10], caption),
            ])
        story.extend([para(copy["sources"], heading), table(evidence_rows, [27, 36, 21, 16], header=True)])

    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return buffer.getvalue()


def build_ai_report_pdf(report: dict, target: dict | None = None, language: str = "en-US") -> bytes:
    from app.professional_report.evidence_recovery import recover_report

    professional = _professional_report_artifact(recover_report(report))
    if professional:
        return _build_professional_report_pdf(professional, target, language)
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        KeepTogether,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    report = _professional_pdf_projection(report)
    target = target or {}
    language_key = _language_key(language)
    prefer_cjk = language_key in {"zh-CN", "zh-TW", "ja", "ko"} or _has_cjk_text(report) or _has_cjk_text(target)
    font_name = _register_report_pdf_font(language=language, prefer_cjk=prefer_cjk)
    is_rtl = language_key == "ar"
    width, height = A4
    buf = BytesIO()
    labels = _report_pdf_labels(language)

    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        rightMargin=16 * mm,
        leftMargin=16 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title=labels["title"],
    )
    content_width = width - doc.leftMargin - doc.rightMargin
    styles = getSampleStyleSheet()
    base_style = ParagraphStyle(
        "ReportBase",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=9.5,
        leading=15,
        textColor=colors.HexColor("#273449"),
        spaceAfter=4,
        shaping=is_rtl,
        alignment=TA_RIGHT if is_rtl else TA_LEFT,
    )
    small_style = ParagraphStyle(
        "ReportSmall",
        parent=base_style,
        fontSize=8,
        leading=11,
        textColor=colors.HexColor("#667085"),
    )
    title_style = ParagraphStyle(
        "ReportTitle",
        parent=base_style,
        fontSize=22,
        leading=28,
        textColor=colors.white,
        spaceAfter=2,
    )
    section_style = ParagraphStyle(
        "ReportSection",
        parent=base_style,
        fontSize=13,
        leading=17,
        textColor=colors.HexColor("#0f2f55"),
        spaceBefore=10,
        spaceAfter=7,
    )
    table_head_style = ParagraphStyle(
        "ReportTableHead",
        parent=base_style,
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#667085"),
    )
    table_value_style = ParagraphStyle(
        "ReportTableValue",
        parent=base_style,
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#111827"),
    )

    def clean_text(value: Any) -> str:
        text = _plain_text(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return text.replace("\r\n", "\n").replace("\r", "\n").strip()

    def value_text(value: Any) -> str:
        if value in (None, ""):
            return "-"
        if isinstance(value, dict):
            parts = []
            preferred = ["trend", "direction", "score", "strength", "summary", "value", "signal"]
            keys = [key for key in preferred if key in value] + [key for key in value.keys() if key not in preferred]
            for key in keys[:4]:
                item = value.get(key)
                if item not in (None, "", [], {}):
                    field_label = labels.get(f"field_{key}", str(key).replace("_", " ").title())
                    parts.append(f"{field_label}: {value_text(item)}")
            return "; ".join(parts) or "-"
        if isinstance(value, (list, tuple)):
            return "; ".join(value_text(item) for item in value[:5] if item not in (None, "", [], {})) or "-"
        return clean_text(value)

    def p(text: Any, style: ParagraphStyle = base_style) -> Paragraph:
        return Paragraph(clean_text(text).replace("\n", "<br/>"), style)

    def section(title: str) -> list[Any]:
        return [Spacer(1, 5 * mm), Paragraph(clean_text(title), section_style)]

    def pair_table(items: list[tuple[str, Any]], columns: int = 2) -> Table:
        rows = []
        row = []
        for label, value in items:
            row.append([Paragraph(clean_text(label), table_head_style), Paragraph(value_text(value), table_value_style)])
            if len(row) == columns:
                rows.append(row)
                row = []
        if row:
            while len(row) < columns:
                row.append([Paragraph("", table_head_style), Paragraph("", table_value_style)])
            rows.append(row)

        col_width = content_width / columns
        table = Table(rows, colWidths=[col_width] * columns, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f7f9fc")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d8e1ee")),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#e6edf5")),
            ("LEFTPADDING", (0, 0), (-1, -1), 9),
            ("RIGHTPADDING", (0, 0), (-1, -1), 9),
            ("TOPPADDING", (0, 0), (-1, -1), 7),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return table

    def simple_table(headers: list[str], rows: list[list[Any]]) -> Table:
        data = [[Paragraph(clean_text(header), table_head_style) for header in headers]]
        data.extend([[Paragraph(value_text(value), table_value_style) for value in row] for row in rows])
        table = Table(data, colWidths=[content_width / len(headers)] * len(headers), hAlign="LEFT", repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef4fb")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#42526e")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafcff")]),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#d8e1ee")),
            ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#e6edf5")),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return table

    def bullet_block(items: Any) -> list[Any]:
        if not isinstance(items, list):
            return []
        return [p(f"- {value_text(item)}") for item in items if value_text(item) != "-"]

    def draw_page(canvas_obj: Any, document: Any) -> None:
        canvas_obj.saveState()
        canvas_obj.setFillColor(colors.HexColor("#8a94a6"))
        canvas_obj.setFont(font_name, 7.5)
        if is_rtl:
            canvas_obj.drawRightString(
                width - doc.rightMargin,
                9 * mm,
                labels["disclaimer"],
                direction="RTL",
                shaping=True,
            )
            canvas_obj.drawString(doc.leftMargin, 9 * mm, f"QuantDinger Research · {document.page}")
        else:
            canvas_obj.drawString(doc.leftMargin, 9 * mm, labels["disclaimer"])
            canvas_obj.drawRightString(width - doc.rightMargin, 9 * mm, f"QuantDinger Research · {document.page}")
        canvas_obj.restoreState()

    symbol = report.get("symbol") or target.get("symbol") or ""
    market = report.get("market") or target.get("market") or ""
    decision = _plain_text(report.get("decision") or "HOLD").upper()
    decision_display = _outlook_labels(language).get(decision, decision)
    decision_color = colors.HexColor("#15803d" if decision == "BUY" else "#b91c1c" if decision == "SELL" else "#b7791f")
    story: list[Any] = []
    header = Table([
        [
            [Paragraph(labels["title"], title_style), Paragraph(labels["subtitle"], small_style)],
            [
                Paragraph(labels["decision"], small_style),
                Paragraph(decision_display, ParagraphStyle("Decision", parent=base_style, fontSize=20, leading=24, textColor=decision_color)),
            ],
        ]
    ], colWidths=[content_width * 0.72, content_width * 0.28])
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#102033")),
        ("BOX", (0, 0), (-1, -1), 0, colors.HexColor("#102033")),
        ("LEFTPADDING", (0, 0), (-1, -1), 13),
        ("RIGHTPADDING", (0, 0), (-1, -1), 13),
        ("TOPPADDING", (0, 0), (-1, -1), 13),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 13),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(header)
    story.append(Spacer(1, 6 * mm))
    story.append(pair_table([
        (labels["target"], f"{market}:{symbol}" if market or symbol else "-"),
        (labels["generated"], _now_utc().strftime("%Y-%m-%d %H:%M UTC")),
        (labels["confidence"], report.get("confidence", "-")),
        (labels["decision"], decision_display),
    ], columns=2))

    if report.get("summary"):
        story.extend(section(labels["summary"]))
        story.append(p(report.get("summary")))

    market_data = report.get("market_data") if isinstance(report.get("market_data"), dict) else {}
    plan = report.get("trading_plan") if isinstance(report.get("trading_plan"), dict) else {}
    rr_value = plan.get("risk_reward_ratio")
    if rr_value is None:
        rr_value = plan.get("riskRewardRatio")
    plan_items = [
        (labels["current_price"], market_data.get("current_price")),
        (labels["change_24h"], market_data.get("change_24h")),
        (labels["entry"], plan.get("entry_price") or plan.get("entryPrice")),
        (labels["stop_loss"], plan.get("stop_loss") or plan.get("stopLoss")),
        (labels["take_profit"], plan.get("take_profit") or plan.get("takeProfit")),
        (labels["risk_reward"], rr_value),
    ]
    if any(v not in (None, "") for _, v in plan_items):
        story.extend(section(labels["plan"]))
        story.append(pair_table([(k, "-" if v in (None, "") else v) for k, v in plan_items]))
        if plan.get("rr_warning") or plan.get("rrWarning"):
            warning = Table(
                [[Paragraph(clean_text(labels["rr_warning"]), table_head_style),
                  Paragraph(clean_text(labels["rr_warning_text"]), table_value_style)]],
                colWidths=[content_width * 0.25, content_width * 0.75],
                hAlign="LEFT",
            )
            warning.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#fff7e6")),
                ("BOX", (0, 0), (-1, -1), 0.8, colors.HexColor("#faad14")),
                ("LEFTPADDING", (0, 0), (-1, -1), 9),
                ("RIGHTPADDING", (0, 0), (-1, -1), 9),
                ("TOPPADDING", (0, 0), (-1, -1), 7),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]))
            story.append(Spacer(1, 2 * mm))
            story.append(warning)

    scores = report.get("scores") if isinstance(report.get("scores"), dict) else {}
    if scores:
        story.extend(section(labels["scores"]))
        story.append(pair_table([(str(k).replace("_", " ").title(), v) for k, v in scores.items()]))

    trend = report.get("trend_outlook") or report.get("trendOutlook")
    trend_summary = report.get("trend_outlook_summary") or report.get("trendOutlookSummary")
    if trend_summary or trend:
        story.extend(section(labels["trend"]))
        if trend_summary:
            story.append(p(trend_summary))
        if isinstance(trend, dict):
            story.append(simple_table(
                [labels["horizon"], labels["outlook"]],
                [[str(k), v] for k, v in trend.items()],
            ))

    crypto_summary = report.get("crypto_factor_summary")
    crypto_factors = report.get("crypto_factors") if isinstance(report.get("crypto_factors"), dict) else {}
    if crypto_summary or crypto_factors:
        story.extend(section(labels["crypto"]))
        if crypto_summary:
            story.append(p(crypto_summary))
        if crypto_factors:
            story.append(pair_table([(str(k).replace("_", " "), v) for k, v in crypto_factors.items() if k != "signals"]))

    details = report.get("detailed_analysis") if isinstance(report.get("detailed_analysis"), dict) else {}
    if details:
        story.extend(section(labels["details"]))
        for key, value in details.items():
            story.append(KeepTogether([
                Paragraph(clean_text(str(key).replace("_", " ").title()), ParagraphStyle(
                    f"Detail{key}",
                    parent=base_style,
                    fontSize=10.5,
                    leading=14,
                    textColor=colors.HexColor("#0f2f55"),
                    spaceBefore=3,
                )),
                p(value),
            ]))

    if report.get("reasons"):
        story.extend(section(labels["reasons"]))
        story.extend(bullet_block(report.get("reasons")))
    if report.get("risks"):
        story.extend(section(labels["risks"]))
        story.extend(bullet_block(report.get("risks")))

    indicators = report.get("indicators") if isinstance(report.get("indicators"), dict) else {}
    if indicators:
        story.extend(section(labels["indicators"]))
        story.append(pair_table([(str(k).replace("_", " "), v) for k, v in indicators.items()]))

    doc.build(story, onFirstPage=draw_page, onLaterPages=draw_page)
    return buf.getvalue()
