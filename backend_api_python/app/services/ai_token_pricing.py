"""Pure, decimal-safe pricing and provider usage normalization."""
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from app.utils.public_errors import public_error_message

MILLION = Decimal(1_000_000)
PRECISION = Decimal('0.000001')
RATE_KEYS = ('input', 'output', 'cache_read', 'cache_write')
CACHE_KEYS = ('cache_read', 'cache_write')

MODEL_DISCOVERY_ERROR_CODES = frozenset({
    'invalid_ollama_url', 'local_api_key_not_allowed', 'https_required',
    'model_discovery_docker_localhost', 'model_discovery_local_unreachable',
    'channel_not_found', 'invalid_pricing_assumption', 'native_model_discovery_unavailable',
    'model_discovery_url_required', 'model_discovery_key_required', 'model_discovery_unauthorized',
    'model_discovery_forbidden', 'model_discovery_not_supported', 'model_discovery_rate_limited',
    'model_discovery_redirect', 'model_discovery_unavailable', 'model_discovery_failed',
    'model_discovery_timeout', 'model_discovery_network', 'invalid_model_catalog', 'model_catalog_too_large',
})

PUBLIC_ERROR_CODES = frozenset({
    'invalid_decimal', 'invalid_usage', 'unsupported_managed_usage', 'inconsistent_usage',
    'unpriced_cache_usage', 'invalid_pricing_assumption', 'invalid_catalog', 'obsolete_meter_mode',
    'invalid_attempt_limit', 'invalid_run_budget', 'invalid_channels', 'invalid_channel',
    'invalid_channel_id', 'invalid_provider', 'invalid_channel_url', 'https_required',
    'duplicate_channel_endpoint', 'invalid_key_reference', 'invalid_models', 'invalid_model',
    'invalid_model_rate', 'missing_model_rate', 'invalid_model_limit', 'model_usage_not_verified',
    'default_model_not_in_catalog', 'select_enabled_channel', 'select_verified_model',
    'catalog_revision_conflict', 'meter_schema_not_ready', 'meter_user_required',
    'meter_attempt_limit', 'meter_model_not_priced', 'meter_input_limit', 'meter_user_not_found',
    'meter_pending_limit', 'meter_mode_changed_for_request', 'meter_duplicate_request',
    'meter_budget_exceeded', 'insufficient_credits', 'meter_attempt_not_found',
}) | MODEL_DISCOVERY_ERROR_CODES


class MeteringError(RuntimeError):
    """Fail closed before inference when billing cannot be guaranteed."""

    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details

    @property
    def public_code(self):
        return public_error_message(self, PUBLIC_ERROR_CODES, 'invalid_catalog')


def decimal_value(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise MeteringError('invalid_decimal') from None
    if not number.is_finite() or number < 0 or number > Decimal('1000000000'):
        raise MeteringError('invalid_decimal')
    return number


def money(value):
    return decimal_value(value).quantize(PRECISION, rounding=ROUND_HALF_UP)


def count(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1_000_000_000:
        raise MeteringError('invalid_usage')
    return value


def normalize_usage(payload, protocol='openai'):
    """Return disjoint billable buckets, never sum reasoning twice."""
    if not isinstance(payload, dict):
        raise MeteringError('invalid_usage')
    if protocol == 'google':
        raw = payload.get('usageMetadata')
        if raw is not None and not isinstance(raw, dict):
            raise MeteringError('invalid_usage')
        if not raw or 'promptTokenCount' not in raw or 'candidatesTokenCount' not in raw:
            return None
        prompt = count(raw['promptTokenCount'])
        cached = count(raw.get('cachedContentTokenCount', 0))
        output = count(raw['candidatesTokenCount']) + count(raw.get('thoughtsTokenCount', 0))
        tool = count(raw.get('toolUsePromptTokenCount', 0))
        write = 0
    else:
        raw = payload.get('usage')
        if raw is not None and not isinstance(raw, dict):
            raise MeteringError('invalid_usage')
        if not raw or 'prompt_tokens' not in raw or 'completion_tokens' not in raw:
            return None
        # Managed router loops need a separate verified billing adapter.
        if raw.get('deferred_tools_details'):
            raise MeteringError('unsupported_managed_usage')
        prompt = count(raw['prompt_tokens'])
        output = count(raw['completion_tokens'])
        details = raw.get('prompt_tokens_details') or {}
        if not isinstance(details, dict):
            raise MeteringError('invalid_usage')
        cached = count(details.get('cached_tokens', raw.get('prompt_cache_hit_tokens', 0)))
        write = count(details.get('cache_write_tokens', 0))
        tool = 0
        if protocol == 'grok':
            # xAI can report visible completion and reasoning as separate parts of total_tokens.
            output_details = raw.get('completion_tokens_details') or {}
            if not isinstance(output_details, dict):
                raise MeteringError('invalid_usage')
            reasoning = count(output_details.get('reasoning_tokens', 0))
            if raw.get('total_tokens') == prompt + output + reasoning:
                output += reasoning
    if cached + write > prompt:
        raise MeteringError('inconsistent_usage')
    return {'input': prompt - cached - write + tool, 'output': output,
            'cache_read': cached, 'cache_write': write,
            'total': prompt + output + tool}


def price_usage(usage, rates):
    amount = Decimal(0)
    for key in RATE_KEYS:
        tokens = count(usage[key])
        if key in CACHE_KEYS and rates.get(key) is None:
            if tokens:
                raise MeteringError('unpriced_cache_usage')
            continue
        amount += Decimal(tokens) * decimal_value(rates[key])
    return (amount / MILLION).quantize(PRECISION, rounding=ROUND_HALF_UP)


def recommend_rates(costs, credits_per_usd, multiplier, fee_percent='0'):
    """Cost markup after payment fees; not a promise of net profit."""
    exchange = decimal_value(credits_per_usd)
    markup = decimal_value(multiplier)
    fee = decimal_value(fee_percent) / 100
    if exchange <= 0 or markup < 1 or fee >= 1:
        raise MeteringError('invalid_pricing_assumption')
    return {k: str(money(decimal_value(costs[k]) * exchange * markup / (1 - fee))) for k in RATE_KEYS}
