"""Translate indicator names and descriptions for the marketplace.

Publishing queues one request for all target languages on the AI worker.
Store translations by locale in name_i18n and description_i18n, keeping
the original text for its source language. Missing translations fall back
to the original fields without blocking publication.
"""
from __future__ import annotations

import json
import re
from typing import Dict, Optional, Tuple

from app.services.llm import LLMService
from app.utils.logger import get_logger

logger = get_logger(__name__)


SUPPORTED_LANGUAGES: Dict[str, str] = {
    'zh-CN': 'Simplified Chinese',
    'zh-TW': 'Traditional Chinese',
    'en-US': 'English',
    'ar-SA': 'Arabic',
    'de-DE': 'German',
    'fr-FR': 'French',
    'ja-JP': 'Japanese',
    'ko-KR': 'Korean',
    'th-TH': 'Thai',
    'vi-VN': 'Vietnamese',
}


_ASCII_RATIO_FOR_LATIN = 0.85


def detect_source_language(text: str, fallback: str = 'en-US') -> str:
    """Estimate the source locale from the script when the caller omits it.

    Use the supplied fallback, normally en-US, for ambiguous input.
    """
    if not text:
        return fallback

    has_cjk     = bool(re.search(r'[\u4e00-\u9fff]', text))
    has_kana    = bool(re.search(r'[\u3040-\u30ff]', text))
    has_hangul  = bool(re.search(r'[\uac00-\ud7af]', text))
    has_arabic  = bool(re.search(r'[\u0600-\u06ff]', text))
    has_thai    = bool(re.search(r'[\u0e00-\u0e7f]', text))
    has_viet    = bool(re.search(r'[\u00C0-\u1EF9]', text))

    if has_kana:   return 'ja-JP'
    if has_hangul: return 'ko-KR'
    if has_arabic: return 'ar-SA'
    if has_thai:   return 'th-TH'
    if has_cjk:    return 'zh-CN'
    if has_viet:   return 'vi-VN'
    return fallback


def _build_prompt(name: str, description: str, source_lang: str) -> Tuple[str, str]:
    """Build the system and user messages for the translation request."""
    target_pairs = "\n".join(
        f"  - {code}: {label}"
        for code, label in SUPPORTED_LANGUAGES.items()
    )

    system_prompt = (
        "You are a professional translator specialised in quantitative trading and "
        "technical indicators. Translate the given indicator name and description into "
        "all of the following languages.\n\n"
        "Rules:\n"
        "1. Preserve all technical jargon (RSI, MACD, EMA, Bollinger Bands, "
        "ATR, ADX, etc.) verbatim in every language — never translate the "
        "ticker / formula names.\n"
        "2. Keep the name SHORT (ideally <= 4 words / <=14 CJK characters).\n"
        "3. Keep the description tight: 1-2 sentences, plain prose, no markdown, "
        "no emojis, no quotes.\n"
        "4. If a target language is the same as the source language, copy the "
        "original text unchanged.\n"
        "5. Output STRICT JSON only — no markdown fences, no commentary.\n\n"
        f"Target languages:\n{target_pairs}\n\n"
        'Output schema (every code must appear, even if value is identical to source):\n'
        '{\n'
        '  "name":        { "<code>": "...", ... },\n'
        '  "description": { "<code>": "...", ... }\n'
        '}'
    )

    user_prompt = (
        f"Source language: {source_lang} ({SUPPORTED_LANGUAGES.get(source_lang, source_lang)})\n\n"
        f"Indicator name:\n{name}\n\n"
        f"Indicator description:\n{description}\n"
    )

    return system_prompt, user_prompt


def _coerce_str(val) -> str:
    """Coerce unexpected model output, including lists, mappings and nulls, to text."""
    if val is None:
        return ''
    if isinstance(val, str):
        return val.strip()
    try:
        return str(val).strip()
    except Exception:
        return ''


def translate_indicator(
    name: str,
    description: str,
    source_language: Optional[str] = None,
) -> Tuple[Optional[Dict[str, str]], Optional[Dict[str, str]], str]:
    """Translate the indicator name and description into supported locales.

    Return (name_i18n, description_i18n, resolved_source_language). Infer the
    source language if necessary. Translation maps may be None on failure,
    allowing readers to fall back to the original text.
    """
    src = source_language if source_language in SUPPORTED_LANGUAGES else None
    if not src:
        src = detect_source_language(description or name, fallback='en-US')

    name = (name or '').strip()
    description = (description or '').strip()

    if not name and not description:
        return None, None, src

    try:
        system_prompt, user_prompt = _build_prompt(name, description, src)

        llm = LLMService()
        result = llm.safe_call_llm(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            default_structure={'name': {}, 'description': {}},
        )

        raw_name = result.get('name') if isinstance(result, dict) else None
        raw_desc = result.get('description') if isinstance(result, dict) else None

        if not isinstance(raw_name, dict) and not isinstance(raw_desc, dict):
            logger.warning(
                "translate_indicator: LLM returned no usable dict (raw=%s)",
                str(result)[:200],
            )
            return None, None, src

        name_i18n: Dict[str, str] = {}
        desc_i18n: Dict[str, str] = {}

        for code in SUPPORTED_LANGUAGES.keys():
            n_val = _coerce_str((raw_name or {}).get(code))
            d_val = _coerce_str((raw_desc or {}).get(code))

            if code == src:
                if name:        n_val = name
                if description: d_val = description

            if n_val:
                name_i18n[code] = n_val
            if d_val:
                desc_i18n[code] = d_val

        if src not in name_i18n and src not in desc_i18n:
            logger.warning(
                "translate_indicator: no entry for source language %s after coercion",
                src,
            )
            return None, None, src

        return (name_i18n or None), (desc_i18n or None), src

    except Exception as e:
        logger.warning(f"translate_indicator failed (non-fatal): {e}")
        return None, None, src


def pick_localized(
    raw_text: str,
    i18n_payload,
    accept_lang: str,
    source_lang: Optional[str] = None,
) -> str:
    """Choose a translation from a locale map or JSON string.

    Try the exact request locale, its language family, en-US, the source
    language and finally the original text.
    """
    if not i18n_payload:
        return raw_text or ''

    if isinstance(i18n_payload, str):
        try:
            i18n_payload = json.loads(i18n_payload)
        except Exception:
            return raw_text or ''

    if not isinstance(i18n_payload, dict):
        return raw_text or ''

    val = i18n_payload.get(accept_lang)
    if val:
        return val

    if accept_lang and '-' in accept_lang:
        prefix = accept_lang.split('-')[0].lower() + '-'
        for k, v in i18n_payload.items():
            if isinstance(k, str) and k.lower().startswith(prefix) and v:
                return v

    # English universal fallback
    if 'en-US' in i18n_payload and i18n_payload['en-US']:
        return i18n_payload['en-US']

    if source_lang and source_lang in i18n_payload and i18n_payload[source_lang]:
        return i18n_payload[source_lang]

    return raw_text or ''
