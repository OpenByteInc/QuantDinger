import json

from app.utils.agent_auth import _audit_json


def test_large_audit_response_remains_valid_bounded_json():
    payload = {str(i): '股票\\"' * 300 for i in range(100)}
    encoded = _audit_json(payload)
    assert len(encoded) <= 8000
    assert json.loads(encoded)['truncated'] is True


def test_audit_summary_redacts_credentials_before_serialization():
    payload = {'status': 'ok', 'token': 'private', 'nested': {'api_key': 'private'}}
    encoded = _audit_json(payload)
    assert 'private' not in encoded
    assert json.loads(encoded)['status'] == 'ok'
