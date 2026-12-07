import json
import logging
from unittest.mock import Mock

import pytest
import requests

from app.services.llm import LLMService, LLMAPIError, _redacted_llm_api_error


def response(payload, status=400):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    result.headers['x-request-id'] = 'request-fixture'
    return result


@pytest.mark.parametrize('payload,host,status,expected', [
    ({'error': {'message': 'bad request'}}, 'https://api.atlascloud.ai/api/v1', 400, True),
    ({'message': 'bad request', 'code': 400}, 'https://api.atlascloud.ai/api/v1', 400, True),
    ({'error': {'message': 'bad request', 'type': 'invalid_request_error'}}, 'https://api.atlascloud.ai/api/v1', 400, True),
    ({'error': {'message': 'bad request', 'param': 'temperature'}}, 'https://api.atlascloud.ai/api/v1', 400, False),
    ({'error': {'message': 'bad request', 'code': 'invalid_model'}}, 'https://api.atlascloud.ai/api/v1', 400, False),
    ({'error': {'message': 'bad request', 'type': 'authentication_error'}}, 'https://api.atlascloud.ai/api/v1', 400, False),
    ({'error': {'message': 'unsupported temperature'}}, 'https://api.atlascloud.ai/api/v1', 400, False),
    ({'error': {'message': 'bad request'}, 'usage': {'total_tokens': 4}}, 'https://api.atlascloud.ai/api/v1', 400, False),
    ({'message': 'bad request'}, 'https://other.example/atlascloud', 400, False),
    ({'message': 'bad request'}, 'https://api.atlascloud.ai/api/v1', 500, False),
])
def test_only_bare_atlas_validation_rejection_is_classified(payload, host, status, expected):
    r = response(payload, status)
    assert LLMService._opaque_atlas_rejection(r, host, payload,
        LLMService._provider_error_type_from_value(payload), LLMService._extract_provider_error(r)) is expected
    r.headers['x-generation-id'] = 'already-generated'
    assert not LLMService._opaque_atlas_rejection(r, host, payload,
        LLMService._provider_error_type_from_value(payload), LLMService._extract_provider_error(r))


def test_transport_marks_rejection_and_logs_fingerprint_not_content(monkeypatch, caplog):
    from app.services import ai_token_meter
    monkeypatch.setattr(ai_token_meter, 'runtime_catalog', lambda: None)
    service = LLMService(provider='atlascloud')
    monkeypatch.setattr(service, 'get_max_tokens', lambda: 2048)
    post = Mock(return_value=response({'error': {'message': 'bad request'}}))
    monkeypatch.setattr(service, '_llm_post', post)
    with caplog.at_level(logging.WARNING), pytest.raises(LLMAPIError) as caught:
        service._call_openai_compatible([{'role': 'user', 'content': 'private strategy contents'}],
            'openai/gpt-5.6-sol', 0.2, 'private-api-key', 'https://api.atlascloud.ai/api/v1', 90)
    assert caught.value.error_type == 'opaque_request_rejection'
    assert _redacted_llm_api_error(caught.value).error_type == 'opaque_request_rejection'
    assert post.call_count == 1
    assert 'payload_sha256' in caplog.text and 'request-fixture' in caplog.text
    assert 'private strategy contents' not in caplog.text and 'private-api-key' not in caplog.text


def test_planner_retry_settles_before_new_meter_admission(monkeypatch):
    from app.services import ai_token_meter as meter
    from app.services.copilot_agent import conversation_graph as graph
    service = LLMService(provider='atlascloud')
    sequence = []
    def begin(*args):
        sequence.append('begin')
        return {'id': str(len(sequence)), 'usage': None, 'upstream_id': '', 'response_model': '',
                'snapshot': {'max_output': 2048}}
    def settle(attempt, success):
        sequence.append(('settle', success, bool(attempt.get('rejected'))))
    monkeypatch.setattr(meter, 'begin', begin)
    monkeypatch.setattr(meter, 'settle', settle)
    monkeypatch.setattr(service, 'get_max_tokens', lambda: 2048)
    monkeypatch.setattr(service, '_llm_post', Mock(side_effect=[
        response({'error': {'message': 'bad request'}}),
        response({'choices': [{'message': {'content': '{"answer":"Done"}'}, 'finish_reason': 'stop'}]}, 200),
    ]))
    monkeypatch.setattr(service, 'call_llm_api', lambda messages, **kwargs: service._call_openai_compatible(
        messages, 'openai/gpt-5.6-sol', kwargs['temperature'], 'test-key', 'https://api.atlascloud.ai/api/v1', 90))
    monkeypatch.setattr(graph, 'LLMService', lambda: service)
    assert graph.decide({'request': {'language': 'en-US', 'goal': 'Read results'}}) == {'answer': 'Done'}
    assert sequence == ['begin', ('settle', False, True), 'begin', ('settle', True, False)]
