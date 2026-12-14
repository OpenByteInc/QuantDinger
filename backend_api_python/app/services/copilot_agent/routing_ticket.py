"""Reuse a server-authored route without trusting client-authored plans."""
import hashlib
import json

from itsdangerous import URLSafeTimedSerializer, BadSignature
from app.config.settings import Config


def signer():
    return URLSafeTimedSerializer(Config.SECRET_KEY, salt='copilot-routing-v1')


def binding(user_id, data):
    identity = {'user_id': user_id, **{key: data.get(key) for key in
                ('session_id', 'model', 'message', 'attachments', 'language')}}
    context = data.get('context')
    if isinstance(context, dict) and 'portfolio_review_scope' in context:
        identity['portfolio_review_scope'] = context['portfolio_review_scope']
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def issue(user_id, data, plan, usage):
    return signer().dumps({'binding': binding(user_id, data), 'plan': plan, 'usage': usage})


def read(user_id, data):
    token = data.get('routing_ticket')
    if not isinstance(token, str) or len(token) > 24000:
        return None
    try:
        payload = signer().loads(token, max_age=300)
    except BadSignature:
        return None
    return payload if payload.get('binding') == binding(user_id, data) else None
