import json

import pytest


@pytest.fixture(autouse=True)
def empty_ai_catalog(monkeypatch):
    from app.services import ai_token_catalog
    from app.services import ai_token_meter
    monkeypatch.setattr(ai_token_meter, 'runtime_catalog', lambda: None)
    monkeypatch.setattr(ai_token_catalog, 'load_catalog', lambda: {'channels': [], 'selected_channel': ''})

import requests

from app.services import llm
from app.services.llm import LLMAPIError, LLMService


def response(status=200, payload=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload if payload is not None else {
        "choices": [{"message": {"content": '{"ok": true}'}}]
    }).encode()
    result.headers["x-request-id"] = "synthetic-request-id"
    return result


@pytest.fixture
def gateway(monkeypatch):
    service = LLMService(provider="custom")
    monkeypatch.setattr(llm, "load_addon_config", lambda: {"llm": {"provider": "custom"}})
    monkeypatch.setattr(service, "get_api_key", lambda provider=None: "synthetic-key")
    monkeypatch.setattr(service, "get_base_url", lambda provider=None: "https://gateway.example/v1")
    monkeypatch.setattr(service, "get_default_model", lambda provider=None: "custom-model")
    monkeypatch.setattr(service, "get_max_tokens", lambda: 1000)
    monkeypatch.setattr(service, "_record_model_use", lambda *args: None)
    return service


def transport(monkeypatch, gateway, replies):
    calls = []

    def post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return replies[len(calls) - 1]

    monkeypatch.setattr(gateway, "_llm_post", post)
    return calls


@pytest.mark.parametrize('payload', [{}, {'choices': []}, {'choices': None}, []])
def test_incomplete_success_is_typed_and_never_automatically_replayed(monkeypatch, gateway, payload, caplog):
    calls = transport(monkeypatch, gateway, [response(200, payload)])
    with pytest.raises(LLMAPIError) as caught:
        gateway.call_llm_api([{'role': 'user', 'content': 'PRIVATE_REPORT_836'}],
                             use_fallback=False, try_alternative_providers=False)
    assert caught.value.error_type == 'invalid_response'
    assert caught.value.retryable is False
    assert caught.value.request_id == 'synthetic-request-id'
    assert len(calls) == 1
    assert 'response_fields' in caplog.text
    assert 'PRIVATE_REPORT_836' not in caplog.text


@pytest.mark.parametrize("error", [
    {"param": "response_format", "code": "unsupported_parameter", "message": "Unsupported parameter"},
    {"param": "response_format", "message": "This parameter is not supported"},
    {"message": "Unsupported parameter: 'response_format'."},
    {"message": "Unknown argument: response_format"},
    {"message": "'response_format' is not supported by this model"},
    {"message": "This endpoint does not support response_format"},
])
@pytest.mark.parametrize("status", [400, 422])
def test_explicit_rejection_retries_same_custom_request_once(monkeypatch, gateway, error, status):
    calls = transport(monkeypatch, gateway, [response(status, {"error": error}), response()])
    assert gateway.safe_call_llm("Return JSON", "hello", {}) == {"ok": True}
    assert len(calls) == 2
    first, second = calls
    assert first["json_payload"]["response_format"] == {"type": "json_object"}
    assert "response_format" not in second["json_payload"]
    assert {key: value for key, value in first["json_payload"].items() if key != "response_format"} == second["json_payload"]
    assert {key: value for key, value in first.items() if key != "json_payload"} == {
        key: value for key, value in second.items() if key != "json_payload"
    }


@pytest.mark.parametrize("json_mode", [True, False])
def test_supporting_gateway_keeps_requested_json_mode(monkeypatch, gateway, json_mode):
    calls = transport(monkeypatch, gateway, [response()])
    gateway.call_llm_api([], use_fallback=False, use_json_mode=json_mode)
    assert len(calls) == 1
    assert ("response_format" in calls[0]["json_payload"]) is json_mode


def test_agent_wrap_up_does_not_retry_unsupported_response_format(monkeypatch, gateway):
    replies = [response(400, {"error": {"param": "response_format", "code": "unsupported_parameter"}})]
    calls = transport(monkeypatch, gateway, replies)
    monkeypatch.setattr(llm, 'is_agent_wrap_up_call', lambda: True)
    with pytest.raises(LLMAPIError):
        gateway.call_llm_api([], use_fallback=False, try_alternative_providers=False)
    assert len(calls) == 1


@pytest.mark.parametrize('base_url, model, limit, json_mode', [
    ('https://api.openai.com/v1', 'o3', 'max_completion_tokens', True),
    ('https://api.openai.com/v1', 'gpt-4o-mini', 'max_completion_tokens', True),
    ('https://openrouter.ai/api/v1', 'google/gemini', 'max_completion_tokens', True),
    ('https://api.minimax.io/v1', 'MiniMax-M3.1-Flash', 'max_completion_tokens', False),
    ('https://api.deepseek.com/v1', 'deepseek-flash', 'max_tokens', True),
    ('https://api.x.ai/v1', 'grok-4.7', 'max_tokens', True),
    ('https://api.atlascloud.ai/v1', 'openai/gpt-5.6-sol', 'max_tokens', False),
    ('https://api.atlascloud.ai/v1', 'openai/gpt-6-sol', 'max_tokens', False),
    ('https://api.atlascloud.ai/v1', 'deepseek-ai/deepseek-v3.2', 'max_tokens', False),
    ('https://gateway.example/v1', 'openai/gpt-6-sol', 'max_tokens', True),
    ('https://gateway.example/v1', 'openai/gpt-5.6-sol', 'max_tokens', True),
    ('http://127.0.0.1:11434/v1', 'qwen:latest', 'max_tokens', True),
])
def test_provider_chat_and_stream_send_documented_options(monkeypatch, gateway, base_url, model, limit, json_mode):
    stream = response()
    stream.iter_lines = lambda **kwargs: [b'data: [DONE]']
    stream.close = lambda: None
    calls = transport(monkeypatch, gateway, [response(), stream])
    assert gateway._call_openai_compatible([], model, 0.7, '', base_url, 10) == '{"ok": true}'
    assert list(gateway._stream_openai_compatible([], model, 0.7, '', base_url, 10)) == []
    chat, streaming = (call['json_payload'] for call in calls)
    assert chat[limit] == streaming[limit] == 1000
    assert 'temperature' not in chat and 'temperature' not in streaming
    assert ('response_format' in chat) == json_mode
    assert 'response_format' not in streaming
    assert streaming['stream_options'] == {'include_usage': True}
    if model.startswith('MiniMax-'):
        assert chat['reasoning_split'] is streaming['reasoning_split'] is True


@pytest.mark.parametrize('provider', [llm.LLMProvider.OPENAI, llm.LLMProvider.OPENROUTER, llm.LLMProvider.GROK])
def test_structured_requests_retry_explicit_unsupported_format_on_same_provider(monkeypatch, gateway, provider):
    rejected = response(400, {'error': {'param': 'response_format', 'code': 'unsupported_parameter'}})
    rejected.close = lambda: None
    calls = transport(monkeypatch, gateway, [rejected, response()])
    gateway.call_llm_api([], model='test-model', provider=provider, use_fallback=False)
    assert len(calls) == 2
    assert calls[0]['json_payload'].pop('response_format') == {'type': 'json_object'}
    assert calls[0] == calls[1]


def test_minimax_success_status_with_business_error_is_not_a_valid_answer(monkeypatch, gateway):
    calls = transport(monkeypatch, gateway, [response(200, {'base_resp': {'status_code': 1004}})])
    with pytest.raises(LLMAPIError) as caught:
        gateway._call_openai_compatible([], 'MiniMax-M3.1-Flash', 0.7, 'key', 'https://api.minimax.io/v1', 10)
    assert caught.value.error_type == 'authentication'
    assert caught.value.retryable is False
    assert len(calls) == 1


def test_atlas_json_mode_applies_only_to_the_advertised_model(monkeypatch, gateway):
    base_url = 'https://api.atlascloud.ai/v1'
    flash = 'deepseek-ai/deepseek-v4-flash'
    sol = 'openai/gpt-5.6-sol'
    monkeypatch.setattr(llm, 'selected_channel', lambda: {
        'provider': 'atlascloud', 'base_url': base_url,
        'models': [{'id': flash, 'json_mode': True}, {'id': sol}],
    })
    monkeypatch.setattr(gateway, 'get_base_url', lambda provider=None: base_url)
    calls = transport(monkeypatch, gateway, [response(), response(), response()])
    gateway.call_llm_api([], model=flash, provider=llm.LLMProvider.ATLASCLOUD)
    gateway.call_llm_api([], model=sol, provider=llm.LLMProvider.ATLASCLOUD)
    gateway.call_llm_api([], model=flash, provider=llm.LLMProvider.ATLASCLOUD, use_json_mode=False)
    assert calls[0]['json_payload']['response_format'] == {'type': 'json_object'}
    assert all('response_format' not in call['json_payload'] for call in calls[1:])


@pytest.mark.parametrize('has_usage', [False, True])
def test_atlas_format_rejection_is_only_retried_without_usage(monkeypatch, gateway, has_usage):
    base_url = 'https://api.atlascloud.ai/v1'
    model = 'deepseek-ai/deepseek-v4-flash'
    monkeypatch.setattr(llm, 'selected_channel', lambda: {
        'provider': 'atlascloud', 'base_url': base_url, 'models': [{'id': model, 'json_mode': True}],
    })
    monkeypatch.setattr(gateway, 'get_base_url', lambda provider=None: base_url)
    payload = {'error': {'param': 'response_format', 'code': 'unsupported_parameter'}}
    if has_usage:
        payload['usage'] = {'total_tokens': 10}
    calls = transport(monkeypatch, gateway, [response(400, payload), response()])
    if has_usage:
        with pytest.raises(LLMAPIError):
            gateway.call_llm_api([], model=model, provider=llm.LLMProvider.ATLASCLOUD)
        assert len(calls) == 1
    else:
        gateway.call_llm_api([], model=model, provider=llm.LLMProvider.ATLASCLOUD)
        assert len(calls) == 2
        assert 'response_format' not in calls[1]['json_payload']


@pytest.mark.parametrize("status, payload", [
    (400, {"error": {"param": "temperature", "code": "unsupported_parameter"}}),
    (400, {"error": {"param": "response_format", "message": "JSON must appear in messages"}}),
    (400, {"error": {"message": "Invalid model"}}),
    (400, {"error": {"message": "The response_format value must be an object"}}),
    (400, {"error": {"param": "response_format", "code": "unsupported_parameter"}, "choices": [{"index": 0}]}),
    (401, {"error": {"param": "response_format", "code": "unsupported_parameter"}}),
    (429, {"error": {"param": "response_format", "code": "unsupported_parameter"}}),
    (500, {"error": {"param": "response_format", "code": "unsupported_parameter"}}),
    (400, ["unsupported response_format"]),
    (400, {"error": "unsupported response_format"}),
])
def test_unrelated_failures_do_not_trigger_compatibility_retry(monkeypatch, gateway, status, payload):
    calls = transport(monkeypatch, gateway, [response(status, payload)])
    with pytest.raises(LLMAPIError):
        gateway.call_llm_api([], use_fallback=False, try_alternative_providers=False)
    assert len(calls) == 1


def test_compatibility_retry_is_bounded_and_retains_error_metadata(monkeypatch, gateway):
    rejected = {"error": {"param": "response_format", "code": "unsupported_parameter"}}
    calls = transport(monkeypatch, gateway, [response(400, rejected), response(400, rejected)])
    with pytest.raises(LLMAPIError) as caught:
        gateway.call_llm_api([], use_fallback=False)
    assert len(calls) == 2
    assert caught.value.status_code == 400
    assert caught.value.request_id == "synthetic-request-id"


def test_successful_non_json_output_uses_existing_parse_fallback(monkeypatch, gateway):
    calls = transport(monkeypatch, gateway, [response(payload={"choices": [{"message": {"content": "invalid JSON"}}]})])
    result = gateway.safe_call_llm("Return JSON", "hello", {"ok": False})
    assert result["ok"] is False
    assert result["report"].startswith("Failed to parse analysis result JSON")
    assert len(calls) == 1


def test_other_providers_do_not_enable_custom_gateway_retry(monkeypatch, gateway):
    calls = transport(monkeypatch, gateway, [response(400, {
        "error": {"param": "response_format", "code": "unsupported_parameter"}
    })])
    with pytest.raises(LLMAPIError):
        gateway._call_openai_compatible([], "model", 0.7, "key", "https://api.example/v1", 20)
    assert len(calls) == 1
