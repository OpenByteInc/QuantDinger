from decimal import Decimal
import pytest
from app.services.ai_token_pricing import normalize_usage, price_usage, recommend_rates, MeteringError, decimal_value
from app.services.ai_token_catalog import validate_catalog, public_catalog, DEFAULT_CONFIG
from app.services.billing_service import BillingService, BillingError


def test_disjoint_openai_cache_and_reasoning():
    usage = normalize_usage({'usage': {'prompt_tokens': 1000, 'completion_tokens': 200,
        'prompt_tokens_details': {'cached_tokens': 300, 'cache_write_tokens': 100},
        'completion_tokens_details': {'reasoning_tokens': 150}}})
    assert usage == dict(input=600, output=200, cache_read=300, cache_write=100, total=1200)
    assert price_usage(usage, dict(input='100', output='400', cache_read='10', cache_write='125')) == Decimal('0.155500')


def test_google_thoughts_and_tool_tokens():
    usage = normalize_usage({'usageMetadata': {'promptTokenCount': 100, 'cachedContentTokenCount': 30,
        'candidatesTokenCount': 20, 'thoughtsTokenCount': 40, 'toolUsePromptTokenCount': 10}}, 'google')
    assert usage == dict(input=80, output=60, cache_read=30, cache_write=0, total=170)


@pytest.mark.parametrize('reported_completion', [9, 103])
def test_grok_counts_reasoning_tokens_once(reported_completion):
    usage = normalize_usage({'usage': {
        'prompt_tokens': 32, 'completion_tokens': reported_completion, 'total_tokens': 135,
        'prompt_tokens_details': {'cached_tokens': 6},
        'completion_tokens_details': {'reasoning_tokens': 94},
    }}, 'grok')
    assert usage == dict(input=26, output=103, cache_read=6, cache_write=0, total=135)


def test_deepseek_cache_hit():
    usage = normalize_usage({'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'prompt_cache_hit_tokens': 80}})
    assert usage['input'] == 20 and usage['cache_read'] == 80


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1', None, 'bad', '1e999'])
def test_invalid_prices(value):
    with pytest.raises(MeteringError):
        decimal_value(value)


@pytest.mark.parametrize('usage', [
    {'prompt_tokens': -1, 'completion_tokens': 1},
    {'prompt_tokens': True, 'completion_tokens': 1},
    {'prompt_tokens': 1.5, 'completion_tokens': 1},
    {'prompt_tokens': 1, 'completion_tokens': 1, 'prompt_tokens_details': {'cached_tokens': 2}},
    {'prompt_tokens': 1, 'completion_tokens': 1, 'deferred_tools_details': {'turns': 2}},
    {'prompt_tokens': 1, 'completion_tokens': 1, 'prompt_tokens_details': 'invalid'},
    'invalid',
])
def test_invalid_usage_never_billed(usage):
    with pytest.raises(MeteringError):
        normalize_usage({'usage': usage})


def test_missing_usage_not_zero():
    assert normalize_usage({}) is None
    assert normalize_usage({'usage': {'total_tokens': 20}}) is None
    assert normalize_usage({'usage': {'prompt_tokens': 0, 'completion_tokens': 0}})['total'] == 0


def test_margin_and_payment_fee():
    costs = dict(input='2.5', output='15', cache_read='.25', cache_write='0')
    assert recommend_rates(costs, '100', '1.5')['input'] == '375.000000'
    assert recommend_rates(costs, '100', '2')['output'] == '3000.000000'
    assert recommend_rates(costs, '100', '1.5', '4')['input'] == '390.625000'


def test_no_fixed_ai_prices_even_if_old_config_survives(monkeypatch):
    service = BillingService()
    monkeypatch.setattr(service, 'get_billing_config', lambda: {'cost_ai_copilot_chat': 999, 'cost_backtest': 30})
    with pytest.raises(BillingError, match='ai_requires_token_meter'):
        service.get_feature_cost('ai_copilot_chat')
    assert service.get_feature_cost('backtest') == 30


def test_enforcement_requires_verified_default():
    with pytest.raises(MeteringError, match='select_enabled_channel'):
        validate_catalog({**DEFAULT_CONFIG, 'selected_channel': 'missing'})
    validate_catalog(dict(DEFAULT_CONFIG))
    with pytest.raises(MeteringError, match='obsolete_meter_mode'):
        validate_catalog({**DEFAULT_CONFIG, 'mode': 'shadow'})


def test_secrets_never_returned():
    public = public_catalog({'channels': [{'encrypted_key': 'secret', 'key_env': ''}]})
    assert 'secret' not in str(public)
    assert public['channels'][0]['has_key'] is True


def cache_catalog():
    model = dict(id='test-model', enabled=True, usage_verified=True, max_input=1000, max_output=100,
                 rates=dict(input='100', output='400', cache_read=None, cache_write=None))
    channel = dict(id='test', provider='custom', base_url='https://example.com/v1', enabled=True,
                   default_model='test-model', models=[model])
    return {**DEFAULT_CONFIG, 'channels': [channel], 'selected_channel': 'test'}, model


def test_blank_cache_is_optional_but_not_free():
    config, model = cache_catalog()
    validate_catalog(config)
    usage = dict(input=1000, output=200, cache_read=0, cache_write=0)
    assert price_usage(usage, model['rates']) == Decimal('0.180000')
    for key in ('cache_read', 'cache_write'):
        with pytest.raises(MeteringError, match='unpriced_cache_usage'):
            price_usage({**usage, key: 1}, model['rates'])


@pytest.mark.parametrize('value', [None, '', '   '])
def test_blank_cache_normalizes_to_null_without_policy_flags(value):
    config, model = cache_catalog()
    model['rates']['cache_read'] = value
    model['rates'].pop('cache_write')
    validate_catalog(config)
    assert model['rates']['cache_read'] is None
    assert model['rates']['cache_write'] is None


@pytest.mark.parametrize('key', ['input', 'output'])
def test_input_and_output_cannot_be_blank(key):
    config, model = cache_catalog()
    model['rates'][key] = ''
    with pytest.raises(MeteringError, match='missing_model_rate') as error:
        validate_catalog(config)
    assert error.value.details == {'channel': 'test', 'model': 'test-model', 'field': key}


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1', 'bad'])
def test_model_rate_error_identifies_model_and_bucket(value):
    config, model = cache_catalog()
    model['rates']['output'] = value
    with pytest.raises(MeteringError, match='invalid_model_rate') as error:
        validate_catalog(config)
    assert error.value.details['field'] == 'output'
    assert error.value.details['model'] == 'test-model'


@pytest.mark.parametrize('value', ['NaN', 'Infinity', '-1', 'bad'])
def test_nonblank_cache_rates_still_validate(value):
    config, model = cache_catalog()
    model['rates']['cache_read'] = value
    with pytest.raises(MeteringError, match='invalid_model_rate'):
        validate_catalog(config)


def test_numeric_rates_are_source_of_truth_and_old_flags_are_removed():
    config, model = cache_catalog()
    model['cache_not_applicable'] = ['cache_write']
    model['rates']['cache_write'] = '125'
    validate_catalog(config)
    assert model['rates']['cache_write'] == '125'
    assert 'cache_not_applicable' not in model
    model['enabled'] = False
    config['selected_channel'] = ''
    validate_catalog(config)
    assert model['rates']['cache_read'] is None
